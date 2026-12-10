from datetime import datetime, timedelta, timezone
from io import BytesIO
from zipfile import ZipFile

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app.database.base import Base
from app.database.session import create_database_engine, get_db
from app.main import app
from app.models import (
    AgeGroup,
    AssignmentStatus,
    AuditLog,
    Event,
    EventStatus,
    OutboxMessage,
    Shift,
    ShiftAssignment,
    ShiftStatus,
    Volunteer,
    VolunteerStatus,
)
from app.services.admin import (
    AdminWorkflowError,
    anonymize_volunteer,
    assign_volunteer,
    promote_first_waitlisted,
    reject_volunteer,
)
from app.services.volunteers import deterministic_email_hash, normalize_email


@pytest.fixture()
def db(tmp_path):
    engine = create_database_engine(f"sqlite:///{tmp_path / 'admin-workflows.db'}")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    with Session() as session:
        yield session


def build_shift(db, capacity=1):
    start = datetime.now(timezone.utc) + timedelta(days=1)
    event = Event(name="Test", slug="admin-test", status=EventStatus.registration_open)
    shift = Shift(
        event=event,
        title="Info",
        starts_at=start,
        ends_at=start + timedelta(hours=2),
        needed_count=capacity,
        status=ShiftStatus.open,
    )
    db.add_all([event, shift])
    db.commit()
    return event, shift


def volunteer_for(db, event, number):
    email = f"person{number}@example.invalid"
    volunteer = Volunteer(
        event=event,
        first_name="Demo",
        last_name=str(number),
        email=email,
        email_normalized=normalize_email(email),
        email_hash=deterministic_email_hash(email),
        age_group=AgeGroup.adult,
    )
    db.add(volunteer)
    db.flush()
    return volunteer


def test_promote_first_waitlisted_preserves_order_and_audits(db):
    event, shift = build_shift(db)
    first = volunteer_for(db, event, 1)
    second = volunteer_for(db, event, 2)
    assignment = ShiftAssignment(
        volunteer=first,
        shift=shift,
        assignment_status=AssignmentStatus.waitlisted,
        registered_at=datetime.now(timezone.utc),
    )
    later = ShiftAssignment(
        volunteer=second,
        shift=shift,
        assignment_status=AssignmentStatus.waitlisted,
        registered_at=datetime.now(timezone.utc) + timedelta(minutes=1),
    )
    db.add_all([assignment, later])
    db.commit()

    promoted = promote_first_waitlisted(db, shift)

    assert promoted.id == assignment.id
    assert promoted.assignment_status == AssignmentStatus.confirmed
    assert later.assignment_status == AssignmentStatus.waitlisted
    assert db.scalar(select(AuditLog).where(AuditLog.entity_id == str(assignment.id)))
    assert db.scalar(
        select(OutboxMessage).where(OutboxMessage.kind == "waitlist_promoted")
    )


@pytest.mark.parametrize("shift_status", [ShiftStatus.closed, ShiftStatus.cancelled])
def test_waitlist_cannot_be_promoted_on_inactive_shift(db, shift_status):
    event, shift = build_shift(db)
    waiting = ShiftAssignment(
        volunteer=volunteer_for(db, event, 1),
        shift=shift,
        assignment_status=AssignmentStatus.waitlisted,
    )
    shift.status = shift_status
    db.add(waiting)
    db.commit()

    with pytest.raises(AdminWorkflowError, match="kein Nachrücken möglich"):
        promote_first_waitlisted(db, shift)
    db.rollback()

    db.refresh(waiting)
    assert waiting.assignment_status == AssignmentStatus.waitlisted
    assert waiting.confirmed_at is None
    assert db.scalar(select(AuditLog)) is None
    assert db.scalar(select(OutboxMessage)) is None


def test_planning_disables_waitlist_promotion_after_shift_cancellation(db, monkeypatch):
    event, shift = build_shift(db)
    waiting = ShiftAssignment(
        volunteer=volunteer_for(db, event, 1),
        shift=shift,
        assignment_status=AssignmentStatus.waitlisted,
    )
    db.add(waiting)
    db.commit()
    planning_path = f"/admin/veranstaltungen/{event.id}"
    promotion_path = f"/admin/schichten/{shift.id}/warteliste/nachruecken"
    Session = sessionmaker(bind=db.get_bind())

    def override_get_db():
        with Session() as session:
            yield session

    def unexpected_send(*_args):
        pytest.fail("A cancelled shift must not trigger the mail dispatcher.")

    monkeypatch.setitem(app.dependency_overrides, get_db, override_get_db)
    monkeypatch.setattr("app.main.send_pending_automatic_messages", unexpected_send)
    client = TestClient(app, headers={"Sec-Fetch-Site": "same-origin"})

    before = client.get(planning_path)
    assert before.status_code == 200
    assert promotion_path in before.text

    shift.status = ShiftStatus.cancelled
    db.commit()

    after = client.get(planning_path)
    assert after.status_code == 200
    assert "1 Warteliste" in after.text
    assert promotion_path not in after.text
    result = client.post(promotion_path)
    assert result.status_code == 422
    assert "kein Nachrücken möglich" in result.text

    db.refresh(waiting)
    assert waiting.assignment_status == AssignmentStatus.waitlisted
    assert db.scalar(select(AuditLog)) is None
    assert db.scalar(select(OutboxMessage)) is None


def test_rejection_cancels_active_work_and_queues_explanation(db):
    event, shift = build_shift(db)
    volunteer = volunteer_for(db, event, 1)
    assignment = ShiftAssignment(
        volunteer=volunteer,
        shift=shift,
        assignment_status=AssignmentStatus.confirmed,
    )
    db.add(assignment)
    db.commit()

    message = reject_volunteer(db, volunteer, "Leider keine passende Aufgabe frei.")

    assert volunteer.status == VolunteerStatus.rejected
    assert volunteer.edit_token_revoked_at is not None
    assert assignment.assignment_status == AssignmentStatus.rejected
    assert message is not None
    assert message.delivery_mode == "automatic"
    assert "keine passende Aufgabe" in message.body
    assert db.scalar(select(AuditLog).where(AuditLog.action == "volunteer.rejected"))


def test_waitlist_cannot_be_promoted_over_capacity(db):
    event, shift = build_shift(db)
    confirmed = volunteer_for(db, event, 1)
    waiting = volunteer_for(db, event, 2)
    db.add_all(
        [
            ShiftAssignment(
                volunteer=confirmed,
                shift=shift,
                assignment_status=AssignmentStatus.confirmed,
            ),
            ShiftAssignment(
                volunteer=waiting,
                shift=shift,
                assignment_status=AssignmentStatus.waitlisted,
            ),
        ]
    )
    db.commit()

    with pytest.raises(AdminWorkflowError, match="keinen freien Platz"):
        promote_first_waitlisted(db, shift)


def test_anonymization_removes_personal_data_but_keeps_assignments(db):
    event, shift = build_shift(db)
    volunteer = volunteer_for(db, event, 1)
    volunteer.phone = "+43 123"
    volunteer.dietary_needs = "sensibel"
    assignment = ShiftAssignment(
        volunteer=volunteer,
        shift=shift,
        assignment_status=AssignmentStatus.confirmed,
    )
    db.add(assignment)
    db.commit()

    anonymize_volunteer(db, volunteer)

    assert volunteer.first_name == "Anonymisiert"
    assert volunteer.phone is None
    assert volunteer.dietary_needs is None
    assert volunteer.edit_token_hash is None
    assert volunteer.anonymized_at is not None
    assert db.get(ShiftAssignment, assignment.id) is not None
    assert db.scalar(select(AuditLog).where(AuditLog.action == "volunteer.anonymized"))


@pytest.mark.parametrize("already_anonymized", [False, True])
def test_anonymization_redacts_mail_snapshots(db, already_anonymized):
    event, _ = build_shift(db)
    selected = volunteer_for(db, event, 1)
    other = volunteer_for(db, event, 2)
    original_email = selected.email
    if already_anonymized:
        # Simulate mail copies retained by an earlier release.
        anonymize_volunteer(db, selected)

    selected.participation_source = "public"
    selected.participation_requested_at = datetime.now(timezone.utc)
    selected.participation_confirmed_at = datetime.now(timezone.utc)
    for kind, mode, sent, recipient in [
        ("email_verification", "automatic", False, original_email),
        ("participation_confirmed", "manual", False, None),
        ("participation_confirmed", "automatic", True, original_email),
    ]:
        db.add(
            OutboxMessage(
                volunteer_id=selected.id,
                kind=kind,
                subject=f"Nachricht an {original_email}",
                body="Fiktiver Bearbeitungslink /anmeldung/testreferenz",
                html_body="<p>Fiktiver Bearbeitungslink</p>",
                recipient_email=recipient,
                delivery_mode=mode,
                sent_at=datetime.now(timezone.utc) if sent else None,
                last_error=None if sent else f"Fehler für {original_email}",
            )
        )
    untouched = OutboxMessage(
        volunteer_id=other.id,
        kind="briefing",
        subject="Anderes Briefing",
        body="Eigener Inhalt",
        recipient_email=other.email,
        delivery_mode="manual",
    )
    db.add(untouched)
    db.commit()

    records = select(OutboxMessage).where(OutboxMessage.volunteer_id == selected.id)
    history = {m.id: (m.kind, m.created_at, m.sent_at) for m in db.scalars(records)}
    assert len(history) == 3
    anonymize_volunteer(db, selected)
    db.expire_all()

    assert selected.participation_source is None
    assert selected.participation_requested_at is None
    assert selected.participation_confirmed_at is None
    redacted = db.scalars(records).all()
    assert {m.id: (m.kind, m.created_at, m.sent_at) for m in redacted} == history
    for message in redacted:
        assert message.recipient_email is None
        assert message.subject == "Anonymisiert"
        assert message.body == ""
        assert message.html_body is None
        assert message.last_error is None
        assert message.delivery_mode == "disabled"
    assert untouched.recipient_email == other.email
    assert untouched.subject == "Anderes Briefing"
    assert untouched.body == "Eigener Inhalt"
    assert untouched.delivery_mode == "manual"
    audit = select(AuditLog).where(
        AuditLog.action == "volunteer.anonymized",
        AuditLog.entity_id == str(selected.id),
    )
    assert len(db.scalars(audit).all()) == 1


def test_admin_anonymization_updates_contact_exports_and_printouts(db, monkeypatch):
    event, shift = build_shift(db, capacity=2)
    selected = volunteer_for(db, event, 1)
    other = volunteer_for(db, event, 2)
    selected.last_name = "Testperson-Auskunft"
    other.last_name = "Kontrollperson"
    selected.phone = "+430000000001"
    for volunteer in (selected, other):
        db.add(
            ShiftAssignment(
                volunteer=volunteer,
                shift=shift,
                assignment_status=AssignmentStatus.confirmed,
            )
        )
    db.commit()

    session_factory = sessionmaker(bind=db.get_bind())

    def request_session():
        with session_factory() as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_db, request_session)
    detail_path = f"/admin/ehrenamtliche/{selected.id}"
    contact_path = f"/admin/export/veranstaltungen/{event.id}/kontakte.csv"
    print_path = f"/admin/veranstaltungen/{event.id}/druck"
    event_outputs = [
        contact_path,
        f"/admin/export/veranstaltungen/{event.id}/schichten.csv",
        f"{print_path}/schichtplan",
        f"{print_path}/check-in",
        f"{print_path}/qr-check-in",
    ]
    qr_path = f"/admin/zuteilungen/{selected.assignments[0].id}/qr.svg"
    control_assignment_id = other.assignments[0].id
    name, email, phone = selected.last_name, selected.email, selected.phone

    with TestClient(app) as client:
        for report in ("kontakte", "schichten"):
            path = f"/admin/export/veranstaltungen/{event.id}/{report}.xlsx"
            workbook = client.get(path)
            assert workbook.status_code == 200
            assert workbook.headers["content-type"].endswith("spreadsheetml.sheet")
            assert (
                f'filename="{event.slug}-{report}.xlsx"'
                in workbook.headers["content-disposition"]
            )
            with ZipFile(BytesIO(workbook.content)) as archive:
                cells = archive.read("xl/sharedStrings.xml").decode("utf-8")
                assert name in cells
                if report == "kontakte":
                    assert phone in cells
        assert client.get(qr_path).status_code == 200
        for path in [detail_path, *event_outputs]:
            before = client.get(path)
            assert before.status_code == 200
            assert name in before.text
            if path in (detail_path, contact_path):
                assert email in before.text
                assert phone in before.text

        result = client.post(
            f"{detail_path}/anonymisieren",
            data={"confirm": "ANONYMISIEREN"},
            headers={"Sec-Fetch-Site": "same-origin"},
            follow_redirects=False,
        )
        assert result.status_code == 303
        assert result.headers["location"] == detail_path

        assert client.get(qr_path).status_code == 404
        assert (
            client.get(f"/admin/zuteilungen/{control_assignment_id}/qr.svg").status_code
            == 200
        )
        for path in [detail_path, *event_outputs]:
            after = client.get(path)
            assert after.status_code == 200
            for value in (name, email, phone):
                assert value not in after.text
            if path in event_outputs:
                assert other.last_name in after.text


def test_admin_assignment_requires_explicit_override_for_time_conflict(db):
    event, first_shift = build_shift(db, capacity=2)
    volunteer = volunteer_for(db, event, 1)
    db.add(
        ShiftAssignment(
            volunteer=volunteer,
            shift=first_shift,
            assignment_status=AssignmentStatus.confirmed,
        )
    )
    overlapping = Shift(
        event=event,
        title="Parallel",
        starts_at=first_shift.starts_at + timedelta(minutes=30),
        ends_at=first_shift.ends_at + timedelta(minutes=30),
        needed_count=2,
        status=ShiftStatus.open,
    )
    db.add(overlapping)
    db.commit()

    with pytest.raises(AdminWorkflowError, match="zweite Bestätigung"):
        assign_volunteer(db, volunteer, overlapping)

    assignment = assign_volunteer(db, volunteer, overlapping, override_conflict=True)
    assert assignment.assignment_status == AssignmentStatus.confirmed


def test_admin_cannot_overbook_but_can_waitlist(db):
    event, shift = build_shift(db)
    first = volunteer_for(db, event, 1)
    second = volunteer_for(db, event, 2)
    assign_volunteer(db, first, shift)

    with pytest.raises(AdminWorkflowError, match="voll"):
        assign_volunteer(db, second, shift)

    assignment = assign_volunteer(db, second, shift, status=AssignmentStatus.waitlisted)
    assert assignment.assignment_status == AssignmentStatus.waitlisted
