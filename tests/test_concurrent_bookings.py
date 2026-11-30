"""Run against file-backed SQLite locally and the disposable PostgreSQL CI service."""

import os
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.orm import sessionmaker

from app.database.base import Base
from app.database.session import create_database_engine
from app.models import (
    AssignmentStatus,
    CheckIn,
    CheckInMaterial,
    Event,
    EventStatus,
    Role,
    Shift,
    ShiftAssignment,
    ShiftStatus,
    Team,
    TeamMaterial,
    Volunteer,
)
from app.services.checkins import CheckInError, check_in_assignment
from app.services.registrations import (
    RegistrationData,
    RegistrationError,
    create_registration,
    get_volunteer_by_edit_token,
    update_registration,
)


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


def test_parallel_checkin_reuses_the_original_checkin(booking_db):
    sessions, event_id, (shift_id, _) = booking_db
    with sessions() as db:
        result = create_registration(
            db, db.get(Event, event_id), contact(1), [shift_id]
        )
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
        assignments = [
            create_registration(db, event, contact(i), [shift_id]).assignments[0].id
            for i in range(2)
        ]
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
