from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app.database.base import Base
from app.database.session import create_database_engine, get_db
from app.main import app
from app.models import (
    AgeGroup,
    AssignmentStatus,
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
from app.services.volunteers import deterministic_email_hash, normalize_email


@pytest.mark.parametrize("cancel_via", [None, "bearbeiten", "status", "loeschen"])
def test_admin_checkin_and_material_return_smoke_flow(tmp_path, cancel_via):
    engine = create_database_engine(f"sqlite:///{tmp_path / 'checkin-route.db'}")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    start = datetime.now(timezone.utc) + timedelta(hours=1)
    with Session() as db:
        event = Event(
            name="Check-in Test",
            slug="checkin",
            status=EventStatus.ongoing,
            goodiebag_offered=True,
        )
        team = Team(event=event, name="Infobereich")
        role = Role(team=team, name="Infopoint")
        radio_material = TeamMaterial(
            team=team,
            name="Team-Funkgerät",
            quantity_required=2,
            quantity_available=2,
            unit="Stück",
        )
        flyers = TeamMaterial(
            team=team,
            name="Flyerpaket",
            quantity_required=10,
            quantity_available=10,
            unit="Paket",
            is_consumable=True,
        )
        shift = Shift(
            event=event,
            role=role,
            title="Infostand",
            starts_at=start,
            ends_at=start + timedelta(hours=2),
            needed_count=2,
            status=ShiftStatus.open,
        )
        email = "checkin@example.invalid"
        volunteer = Volunteer(
            event=event,
            first_name="Demo",
            last_name="Checkin",
            email=email,
            email_normalized=normalize_email(email),
            email_hash=deterministic_email_hash(email),
            age_group=AgeGroup.adult,
        )
        assignment = ShiftAssignment(
            volunteer=volunteer,
            shift=shift,
            assignment_status=AssignmentStatus.confirmed,
        )
        later_email = "later@example.invalid"
        later = Volunteer(
            event=event,
            first_name="Zweite",
            last_name="Ankunft",
            email=later_email,
            email_normalized=normalize_email(later_email),
            email_hash=deterministic_email_hash(later_email),
            age_group=AgeGroup.adult,
        )
        later_assignment = ShiftAssignment(
            volunteer=later, shift=shift, assignment_status=AssignmentStatus.confirmed
        )
        db.add(later_assignment)
        db.add_all(
            [event, team, role, radio_material, flyers, shift, volunteer, assignment]
        )
        db.commit()
        event_id = event.id
        assignment_id = assignment.id
        later_id = later_assignment.id
        shift_id = shift.id
        radio_material_id = radio_material.id
        flyers_id = flyers.id

    def override_get_db():
        with Session() as db:
            yield db

    app.dependency_overrides[get_db] = override_get_db
    try:
        client = TestClient(app, headers={"Sec-Fetch-Site": "same-origin"})
        page = client.get("/admin/check-in")
        assert page.status_code == 200
        assert "Demo Checkin" in page.text
        scan_page = client.get(f"/admin/check-in/scan/{assignment_id}")
        assert scan_page.status_code == 200
        assert "QR-Check-in" in scan_page.text
        assert "Team-Funkgerät" in scan_page.text
        assert "Flyerpaket" in scan_page.text
        qr_response = client.get(f"/admin/zuteilungen/{assignment_id}/qr.svg")
        assert qr_response.status_code == 200
        assert qr_response.headers["content-type"].startswith("image/svg+xml")
        assert b"checkin@example.invalid" not in qr_response.content
        response = client.post(
            f"/admin/check-in/{assignment_id}",
            data={
                "lanyard": "true",
                "radio": "true",
                "material_ids": [str(radio_material_id), str(flyers_id)],
            },
            follow_redirects=False,
        )
        assert response.status_code == 303
        if cancel_via:
            data = {"status": "cancelled", "needed_count": 2}
            if cancel_via == "bearbeiten":
                data.update(
                    title="Infostand",
                    starts_at=start.isoformat(),
                    ends_at=(start + timedelta(hours=2)).isoformat(),
                )
            cancelled = client.post(
                f"/admin/schichten/{shift_id}/{cancel_via}",
                data=data,
                follow_redirects=False,
            )
            assert cancelled.status_code == 303
            blocked = client.get(f"/admin/check-in/scan/{later_id}")
            assert "Diese Schicht wurde abgesagt" in blocked.text
            assert "Jetzt einchecken" not in blocked.text
            found = client.get("/admin/check-in", params={"query": "Ankunft"})
            assert "Diese Schicht wurde abgesagt" in found.text
            assert f'action="/admin/check-in/{later_id}"' not in found.text
            rejected = client.post(
                f"/admin/check-in/{later_id}", follow_redirects=False
            )
            assert rejected.status_code == 422
            assert "Kein neuer Check-in" in rejected.text
            printed = client.get(f"/admin/veranstaltungen/{event_id}/druck/check-in")
            assert "Zweite Ankunft" not in printed.text
            assert "Demo Checkin" in printed.text
            assert "Nur Check-out / Rückgabe" in printed.text
            assert "Stand:" in printed.text
            assert "durch einen neuen Ausdruck ersetzen" in printed.text
            cards = client.get(f"/admin/veranstaltungen/{event_id}/druck/qr-check-in")
            assert "Zweite Ankunft" not in cards.text
            with Session() as db:
                assert db.get(ShiftAssignment, later_id).checkin is None
        checkout_page = client.get("/admin/check-in")
        assert checkout_page.status_code == 200
        assert "beim Check-out zurücknehmen" in checkout_page.text
        assert 'name="goodiebag_received"' in checkout_page.text
        checkout_scan_page = client.get(f"/admin/check-in/scan/{assignment_id}")
        assert "beim Check-out zurücknehmen" in checkout_scan_page.text
        assert "Goodiebag erhalten" in checkout_scan_page.text
        response = client.post(
            f"/admin/check-in/{assignment_id}/check-out",
            data={"goodiebag_received": "true"},
            follow_redirects=False,
        )
        assert response.status_code == 303
        with Session() as db:
            checked = db.get(ShiftAssignment, assignment_id)
            assert checked.assignment_status == AssignmentStatus.attended
            assert checked.checkin.checked_in_at is not None
            assert checked.checkin.lanyard_issued is True
            assert checked.checkin.radio_issued is True
            assert checked.checkin.goodiebag_received is True
            assert checked.checkin.materials_returned_at is not None
            issues = db.query(CheckInMaterial).order_by(CheckInMaterial.id).all()
            assert len(issues) == 2
            radio_issue = next(
                issue for issue in issues if issue.material_id == radio_material_id
            )
            flyer_issue = next(
                issue for issue in issues if issue.material_id == flyers_id
            )
            assert radio_issue.returned_at is not None
            assert flyer_issue.return_required is False
            assert flyer_issue.returned_at is None
        export = client.get(f"/admin/export/veranstaltungen/{event_id}/schichten.csv")
        assert export.status_code == 200
        assert "Goodiebag erhalten" in export.text
        assert ",Ja" in export.text
    finally:
        app.dependency_overrides.clear()
