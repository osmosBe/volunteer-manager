"""Run against file-backed SQLite locally and the disposable PostgreSQL CI service."""

import os
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from threading import Barrier
from threading import Event as ThreadEvent
from uuid import uuid4

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.orm import sessionmaker

from app.database.base import Base
from app.database.session import create_database_engine, lock_for_update
from app.main import update_shift_status
from app.models import (
    AssignmentStatus,
    AuditLog,
    CheckIn,
    CheckInMaterial,
    Event,
    EventStatus,
    OutboxMessage,
    Role,
    Shift,
    ShiftAssignment,
    ShiftStatus,
    Team,
    TeamMaterial,
    Volunteer,
)
from app.services.admin import (
    AdminWorkflowError,
    assign_volunteer,
    change_assignment_status,
    promote_first_waitlisted,
)
from app.services.checkins import CheckInError, check_in_assignment
from app.services.edit_recovery import redeem_edit_link, request_edit_link
from app.services.participation import approve_participation
from app.services.registrations import (
    DuplicateRegistration,
    RegistrationData,
    RegistrationError,
    create_registration,
    get_volunteer_by_edit_token,
    update_registration,
    verify_email_token,
)
from app.services.shift_capacity import available_places


@pytest.fixture()
def booking_db(tmp_path):
    postgres_url = os.environ.get("POSTGRES_TEST_URL")
    url = postgres_url or f"sqlite:///{tmp_path / 'parallel.db'}"
    engine = create_database_engine(url)
    if not postgres_url:
        Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, autoflush=False)
    start = datetime.now(timezone.utc) + timedelta(days=2)
    with sessions.begin() as db:
        event = Event(
            name="Parallel test",
            slug=f"parallel-{uuid4().hex}",
            status=EventStatus.registration_open,
            is_public=True,
        )
        shifts = [
            Shift(
                event=event,
                title=f"Shift {n}",
                starts_at=start + timedelta(hours=n),
                ends_at=start + timedelta(hours=n + 1),
                needed_count=1,
                waitlist_capacity=1,
                status=ShiftStatus.open,
            )
            for n in range(2)
        ]
        db.add_all(shifts)
        db.flush()
        event_id = event.id
        shift_ids = [shift.id for shift in shifts]
    try:
        yield sessions, event_id, shift_ids
    finally:
        with sessions.begin() as db:
            db.execute(delete(Volunteer).where(Volunteer.event_id == event_id))
            db.execute(delete(Event).where(Event.id == event_id))
        engine.dispose()


def contact(index):
    return RegistrationData(
        first_name="Demo",
        last_name="Volunteer",
        email=f"demo-{index}@example.invalid",
        birth_date=date(1990, 1, 1),
        contact_consent=True,
    )


def test_parallel_registrations_respect_capacity_and_waitlist(booking_db):
    sessions, event_id, (shift_id, _) = booking_db
    ready = Barrier(3)

    def register(index):
        with sessions() as db:
            event = db.get(Event, event_id)
            ready.wait(timeout=15)
            try:
                result = create_registration(db, event, contact(index), [shift_id])
            except RegistrationError as exc:
                assert "Warteliste" in str(exc)
                return "full"
            return result.assignments[0].assignment_status.value

    with ThreadPoolExecutor(max_workers=3) as executor:
        assert sorted(executor.map(register, range(3))) == [
            "confirmed",
            "full",
            "waitlisted",
        ]
    with sessions() as db:
        statuses = db.scalars(
            select(ShiftAssignment.assignment_status).where(
                ShiftAssignment.shift_id == shift_id
            )
        )
        assert sorted(status.value for status in statuses) == [
            "confirmed",
            "waitlisted",
        ]


def test_parallel_edits_do_not_duplicate_the_same_assignment(booking_db):
    sessions, event_id, shift_ids = booking_db
    data = contact(1)
    with sessions() as db:
        event = db.get(Event, event_id)
        token = create_registration(db, event, data, shift_ids[:1]).edit_token
    ready = Barrier(2)

    def edit(_):
        with sessions() as db:
            volunteer = get_volunteer_by_edit_token(db, token)
            ready.wait(timeout=15)
            assignments = update_registration(db, volunteer, data, shift_ids)
            return [item.id for item in assignments]

    with ThreadPoolExecutor(max_workers=2) as executor:
        first, second = executor.map(edit, range(2))
    assert first == second
    assert len(set(first)) == 2


def verify_registration(db, result):
    token = re.search(r"/email-bestaetigen/([\w-]+)", result.verification_message.body)[
        1
    ]
    assert verify_email_token(db, token) is not None


def test_parallel_manager_approvals_record_one_decision_and_one_message(booking_db):
    sessions, event_id, (shift_id, _) = booking_db
    with sessions() as db:
        signup = create_registration(
            db, db.get(Event, event_id), contact(1), [shift_id]
        )
        verify_registration(db, signup)
        volunteer_id = signup.volunteer.id
    ready = Barrier(2)

    def approve(index):
        with sessions() as db:
            volunteer = db.get(Volunteer, volunteer_id)
            assert volunteer.participation_pending
            ready.wait(timeout=15)
            return (
                approve_participation(db, volunteer, actor=f"manager-{index}")
                is not None
            )

    with ThreadPoolExecutor(max_workers=2) as executor:
        assert sorted(executor.map(approve, range(2))) == [False, True]
    with sessions() as db:
        assert (
            db.scalar(
                select(func.count())
                .select_from(OutboxMessage)
                .where(
                    OutboxMessage.volunteer_id == volunteer_id,
                    OutboxMessage.kind == "participation_confirmed",
                )
            )
            == 1
        )
        assert (
            db.scalar(
                select(func.count())
                .select_from(AuditLog)
                .where(
                    AuditLog.entity_id == str(volunteer_id),
                    AuditLog.action == "participation.confirmed",
                )
            )
            == 1
        )


def test_parallel_checkin_reuses_the_original_checkin(booking_db):
    sessions, event_id, (shift_id, _) = booking_db
    with sessions() as db:
        result = create_registration(
            db, db.get(Event, event_id), contact(1), [shift_id]
        )
        verify_registration(db, result)
        approve_participation(db, result.volunteer, actor="manager")
        assignment_id = result.assignments[0].id
    ready = Barrier(2)

    def check_in(_):
        with sessions() as db:
            assignment = db.get(ShiftAssignment, assignment_id)
            assert assignment.checkin is None
            ready.wait(timeout=15)
            checkin = check_in_assignment(
                db, assignment, lanyard=True, wristband=False, radio=False, other=None
            )
            return checkin.id, checkin.checked_in_at

    with ThreadPoolExecutor(max_workers=2) as executor:
        first, second = executor.map(check_in, range(2))
    assert first == second
    with sessions() as db:
        assert (
            db.scalar(
                select(func.count(CheckIn.id)).where(
                    CheckIn.assignment_id == assignment_id
                )
            )
            == 1
        )
        assert (
            db.get(ShiftAssignment, assignment_id).assignment_status
            == AssignmentStatus.checked_in
        )


@pytest.mark.parametrize("cancel_first", [True, False])
def test_shift_cancellation_serializes_with_first_arrival(booking_db, cancel_first):
    sessions, event_id, (shift_id, _) = booking_db
    with sessions() as db:
        result = create_registration(
            db, db.get(Event, event_id), contact(1), [shift_id]
        )
        verify_registration(db, result)
        approve_participation(db, result.volunteer, actor="manager")
        assignment_id = result.assignments[0].id

    def cancel(db):
        update_shift_status(
            shift_id, db=db, admin_user=None, status_value="cancelled", needed_count=1
        )

    def arrive(db, assignment):
        check_in_assignment(
            db, assignment, lanyard=True, wristband=False, radio=False, other=None
        )

    loaded = ThreadEvent()

    def second():
        with sessions() as db:
            assignment = db.get(ShiftAssignment, assignment_id)
            assert assignment.shift.status == ShiftStatus.open
            assert assignment.checkin is None
            loaded.set()
            if cancel_first:
                with pytest.raises(CheckInError, match="Schicht wurde abgesagt"):
                    arrive(db, assignment)
            else:
                cancel(db)

    with ThreadPoolExecutor(max_workers=1) as executor:
        with sessions() as db:
            assignment = db.get(ShiftAssignment, assignment_id)
            # Hold the same shift lock as the winning route/service until commit.
            if not cancel_first:
                lock_for_update(db, assignment.volunteer)
            lock_for_update(db, assignment.shift)
            pending = executor.submit(second)
            assert loaded.wait(timeout=10)
            if cancel_first:
                cancel(db)
            else:
                arrive(db, assignment)
        pending.result(timeout=15)

    with sessions() as db:
        assignment = db.get(ShiftAssignment, assignment_id)
        assert assignment.shift.status == ShiftStatus.cancelled
        checkin_count = db.scalar(
            select(func.count(CheckIn.id)).where(CheckIn.assignment_id == assignment_id)
        )
        if cancel_first:
            assert assignment.assignment_status == AssignmentStatus.confirmed
            assert assignment.checked_in_at is None
            assert assignment.checkin is None
            assert checkin_count == 0
        else:
            assert assignment.assignment_status == AssignmentStatus.checked_in
            assert assignment.checkin.lanyard_issued
            assert checkin_count == 1


def test_parallel_checkin_respects_shared_material_stock(booking_db):
    sessions, event_id, (shift_id, _) = booking_db
    with sessions.begin() as db:
        shift = db.get(Shift, shift_id)
        shift.needed_count = 2
        team = Team(event_id=event_id, name="Test team")
        shift.role = Role(team=team, name="Helper")
        material = TeamMaterial(team=team, name="Radio", quantity_available=1)
        db.add(material)
        db.flush()
        material_id = material.id
    with sessions() as db:
        event = db.get(Event, event_id)
        assignments = []
        for i in range(2):
            signup = create_registration(db, event, contact(i), [shift_id])
            verify_registration(db, signup)
            approve_participation(db, signup.volunteer, actor="manager")
            assignments.append(signup.assignments[0].id)
    ready = Barrier(2)

    def issue(assignment_id):
        with sessions() as db:
            assignment = db.get(ShiftAssignment, assignment_id)
            ready.wait(timeout=15)
            try:
                check_in_assignment(
                    db,
                    assignment,
                    lanyard=False,
                    wristband=False,
                    radio=False,
                    other=None,
                    material_ids=[material_id],
                )
            except CheckInError as exc:
                assert "nicht mehr verfügbar" in str(exc)
                return "unavailable"
            return "issued"

    with ThreadPoolExecutor(max_workers=2) as executor:
        assert sorted(executor.map(issue, assignments)) == ["issued", "unavailable"]
    with sessions() as db:
        assert (
            db.scalar(
                select(func.sum(CheckInMaterial.quantity_issued)).where(
                    CheckInMaterial.material_id == material_id
                )
            )
            == 1
        )


@pytest.mark.parametrize(
    "admin_action", ["assign", "confirm", "confirm_pending", "promote"]
)
def test_admin_and_public_booking_share_the_last_place(booking_db, admin_action):
    sessions, event_id, (shift_id, other_shift) = booking_db
    with sessions() as db:
        event = db.get(Event, event_id)
        volunteer = create_registration(db, event, contact(1), [other_shift]).volunteer
        volunteer_id = volunteer.id
        shift = db.get(Shift, shift_id)
        shift.waitlist_capacity = None
        db.commit()
        if admin_action != "assign":
            waiting_id = assign_volunteer(
                db,
                volunteer,
                shift,
                status=(
                    AssignmentStatus.pending
                    if admin_action == "confirm_pending"
                    else AssignmentStatus.waitlisted
                ),
            ).id
    ready = Barrier(2)

    def book(mode):
        with sessions() as db:
            shift = db.get(Shift, shift_id)
            # Load the pre-request view in both sessions before either one writes.
            assert not any(
                a.assignment_status == AssignmentStatus.confirmed
                for a in shift.assignments
            )
            ready.wait(timeout=15)
            try:
                if mode == "public":
                    create_registration(
                        db, db.get(Event, event_id), contact(2), [shift_id]
                    )
                elif mode == "assign":
                    assign_volunteer(db, db.get(Volunteer, volunteer_id), shift)
                elif mode in {"confirm", "confirm_pending"}:
                    change_assignment_status(
                        db,
                        db.get(ShiftAssignment, waiting_id),
                        AssignmentStatus.confirmed,
                    )
                else:
                    promote_first_waitlisted(db, shift)
            except (AdminWorkflowError, RegistrationError) as exc:
                assert "voll" in str(exc) or "keinen freien Platz" in str(exc)
                return "full"
            return "confirmed"

    with ThreadPoolExecutor(max_workers=2) as executor:
        assert sorted(executor.map(book, [admin_action, "public"])) == [
            "confirmed",
            "full",
        ]
    with sessions() as db:
        confirmed = db.scalars(
            select(ShiftAssignment).where(
                ShiftAssignment.shift_id == shift_id,
                ShiftAssignment.assignment_status == AssignmentStatus.confirmed,
            )
        ).one()
        notices = db.scalar(
            select(func.count(OutboxMessage.id)).where(
                OutboxMessage.volunteer_id == volunteer_id,
                OutboxMessage.kind == "waitlist_promoted",
            )
        )
        assert notices == int(
            admin_action == "promote" and confirmed.volunteer_id == volunteer_id
        )


def test_promotion_can_be_retried_after_outbox_write_fails(booking_db, monkeypatch):
    sessions, event_id, (shift_id, other_shift) = booking_db
    with sessions() as db:
        event = db.get(Event, event_id)
        volunteer = create_registration(db, event, contact(1), [other_shift]).volunteer
        volunteer_id = volunteer.id
        assignment_id = assign_volunteer(
            db, volunteer, db.get(Shift, shift_id), status=AssignmentStatus.waitlisted
        ).id

    def fail_queue(*args, **kwargs):
        raise RuntimeError("Simulated outbox failure")

    with monkeypatch.context() as patch:
        patch.setattr("app.services.admin.queue_templated_mail", fail_queue)
        with sessions() as db, pytest.raises(RuntimeError, match="Simulated outbox"):
            promote_first_waitlisted(db, db.get(Shift, shift_id))

    with sessions() as db:
        assert (
            db.get(ShiftAssignment, assignment_id).assignment_status
            == AssignmentStatus.waitlisted
        )
        assert promote_first_waitlisted(db, db.get(Shift, shift_id)).id == assignment_id
        assert (
            db.scalar(
                select(func.count(OutboxMessage.id)).where(
                    OutboxMessage.volunteer_id == volunteer_id,
                    OutboxMessage.kind == "waitlist_promoted",
                )
            )
            == 1
        )


def test_pending_assignment_is_active_but_leaves_the_place_available(booking_db):
    sessions, event_id, (shift_id, _) = booking_db
    with sessions() as db:
        event = db.get(Event, event_id)
        shift = db.get(Shift, shift_id)
        registration = create_registration(db, event, contact(1), [shift_id])
        pending = change_assignment_status(
            db, registration.assignments[0], AssignmentStatus.pending
        )
        edited = update_registration(db, registration.volunteer, contact(1), [shift_id])
        assert edited[0].id == pending.id
        assert edited[0].assignment_status == AssignmentStatus.pending
        assert available_places(db, shift) == 1
        second = create_registration(db, event, contact(2), [shift_id])
        assert second.assignments[0].assignment_status == AssignmentStatus.confirmed
        assert available_places(db, shift) == 0
        with pytest.raises(AdminWorkflowError, match="voll"):
            change_assignment_status(db, pending, AssignmentStatus.confirmed)


def test_parallel_first_registrations_share_one_event_email_across_shifts(booking_db):
    sessions, event_id, shift_ids = booking_db
    ready = Barrier(2)

    def register(shift_id):
        with sessions() as db:
            event = db.get(Event, event_id)
            ready.wait(timeout=15)
            try:
                create_registration(db, event, contact(1), [shift_id])
            except DuplicateRegistration:
                return False
            return True

    with ThreadPoolExecutor(max_workers=2) as executor:
        assert sorted(executor.map(register, shift_ids)) == [False, True]
    with sessions() as db:
        volunteer = db.scalars(
            select(Volunteer).where(Volunteer.event_id == event_id)
        ).one()
        assert len(volunteer.assignments) == 1
        assert (
            len(
                list(
                    db.scalars(
                        select(OutboxMessage).where(
                            OutboxMessage.volunteer_id == volunteer.id
                        )
                    )
                )
            )
            == 1
        )


def test_concurrent_recovery_issues_and_redeems_only_once(booking_db):
    sessions, event_id, (shift_id, _) = booking_db
    with sessions() as db:
        event = db.get(Event, event_id)
        registration = create_registration(db, event, contact(1), [shift_id])
        original = registration.edit_token
    ready = Barrier(2)

    def request_link(_):
        with sessions() as db:
            event = db.get(Event, event_id)
            ready.wait(timeout=15)
            message = request_edit_link(db, event, contact(1).email)
            return message.body if message else None

    with ThreadPoolExecutor(max_workers=2) as executor:
        messages = list(filter(None, executor.map(request_link, range(2))))
    assert len(messages) == 1
    token = re.search(r"/verwaltungslink/([A-Za-z0-9_-]+)", messages[0]).group(1)

    def redeem(_):
        with sessions() as db:
            ready.wait(timeout=15)
            return redeem_edit_link(db, token)

    with ThreadPoolExecutor(max_workers=2) as executor:
        replacements = list(filter(None, executor.map(redeem, range(2))))
    assert len(replacements) == 1
    with sessions() as db:
        assert get_volunteer_by_edit_token(db, original) is None
        assert get_volunteer_by_edit_token(db, replacements[0]) is not None


def test_parallel_template_bootstrap_preserves_existing_customizations(
    booking_db, monkeypatch
):
    from dataclasses import replace
    from threading import local

    from sqlalchemy import event as sql_event

    from app.models import MailTemplate
    from app.services import mail_templates

    sessions, _, _ = booking_db
    engine = sessions.kw["bind"]
    existing = replace(mail_templates.DEFAULT_TEMPLATES[0], key=uuid4().hex)
    addition = replace(existing, key=uuid4().hex)
    monkeypatch.setattr(mail_templates, "DEFAULT_TEMPLATES", (existing,))
    with sessions.begin() as db:
        (item,) = mail_templates.ensure_mail_templates(db)
        item.body_template = "Von der Organisation angepasst"
    monkeypatch.setattr(mail_templates, "DEFAULT_TEMPLATES", (existing, addition))
    ready = Barrier(2)
    state = local()

    def after_first_read(connection, cursor, statement, params, context, many):
        if (
            not getattr(state, "seen", False)
            and statement.startswith("SELECT")
            and "FROM mail_templates" in statement
        ):
            state.seen = True
            ready.wait(timeout=10)

    def bootstrap(_):
        with sessions.begin() as db:
            items = mail_templates.ensure_mail_templates(db)
            return [(item.key, item.body_template) for item in items]

    sql_event.listen(engine, "after_cursor_execute", after_first_read)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            result = list(pool.map(bootstrap, range(2)))
        assert (
            result[0]
            == result[1]
            == [
                (existing.key, "Von der Organisation angepasst"),
                (addition.key, addition.body),
            ]
        )
    finally:
        sql_event.remove(engine, "after_cursor_execute", after_first_read)
        with sessions.begin() as db:
            db.execute(
                delete(MailTemplate).where(
                    MailTemplate.key.in_([existing.key, addition.key])
                )
            )
