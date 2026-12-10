from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app.database.base import Base
from app.database.session import create_database_engine, get_db
from app.main import app
from app.models import (
    AgeGroup,
    AssignmentStatus,
    Event,
    EventStatus,
    Shift,
    ShiftAssignment,
    ShiftStatus,
    Volunteer,
)
from app.services.volunteers import deterministic_email_hash, normalize_email


def test_print_shift_plan_marks_cancellation_without_printing_names(
    tmp_path, monkeypatch
):
    engine = create_database_engine(f"sqlite:///{tmp_path / 'print-plan.db'}")
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine)
    start = datetime(2030, 5, 10, 9, tzinfo=timezone.utc)

    with session_factory() as db:
        event = Event(name="Drucktest", slug="drucktest", status=EventStatus.ongoing)
        cancelled = Shift(
            event=event,
            title="Infostand Früh",
            starts_at=start,
            ends_at=start + timedelta(hours=2),
            status=ShiftStatus.cancelled,
        )
        active = Shift(
            event=event,
            title="Infostand Spät",
            starts_at=start + timedelta(hours=2),
            ends_at=start + timedelta(hours=4),
            status=ShiftStatus.open,
        )
        for shift, name, status in (
            (cancelled, "NochNichtDa", AssignmentStatus.confirmed),
            (cancelled, "VorOrt", AssignmentStatus.checked_in),
            (cancelled, "Ausgecheckt", AssignmentStatus.attended),
            (active, "Aktiv", AssignmentStatus.confirmed),
        ):
            email = f"{name.lower()}@example.invalid"
            person = Volunteer(
                event=event,
                first_name="Demo",
                last_name=name,
                email=email,
                email_normalized=normalize_email(email),
                email_hash=deterministic_email_hash(email),
                age_group=AgeGroup.adult,
            )
            db.add(
                ShiftAssignment(shift=shift, volunteer=person, assignment_status=status)
            )
        db.commit()
        event_id = event.id

    def override_get_db():
        with session_factory() as db:
            yield db

    monkeypatch.setitem(app.dependency_overrides, get_db, override_get_db)
    result = TestClient(app).get(f"/admin/veranstaltungen/{event_id}/druck/schichtplan")

    assert result.status_code == 200
    rows = result.text.split("</tr>")
    cancelled_row = next(row for row in rows if "Infostand Früh" in row)
    active_row = next(row for row in rows if "Infostand Spät" in row)
    assert "Abgesagt" in cancelled_row
    assert "Abgesagt" not in active_row
    assert "Demo Aktiv" in active_row
    for name in ("NochNichtDa", "VorOrt", "Ausgecheckt"):
        assert f"Demo {name}" not in result.text
    with session_factory() as db:
        assert db.query(ShiftAssignment).count() == 4
