from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app.database.base import Base
from app.database.session import create_database_engine, get_db
from app.main import app
from app.models import (
    AgeGroup,
    AssignmentStatus,
    AuditLog,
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


def test_admin_can_create_plan_edit_and_duplicate_event(tmp_path):
    engine = create_database_engine(f"sqlite:///{tmp_path / 'admin-routes.db'}")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)

    def override_get_db():
        with Session() as db:
            yield db

    app.dependency_overrides[get_db] = override_get_db
    start = datetime.now(timezone.utc) + timedelta(days=10)
    try:
        client = TestClient(app, headers={"Sec-Fetch-Site": "same-origin"})
        response = client.post(
            "/admin/veranstaltungen/neu",
            data={
                "name": "Planungstest",
                "slug": "planungstest",
                "start_date": start.date().isoformat(),
                "start_time": start.strftime("%H:%M"),
                "end_date": (start + timedelta(hours=8)).date().isoformat(),
                "end_time": (start + timedelta(hours=8)).strftime("%H:%M"),
                "registration_open_date": (start - timedelta(days=9))
                .date()
                .isoformat(),
                "registration_open_time": "08:00",
                "registration_close_date": (start - timedelta(days=1))
                .date()
                .isoformat(),
                "registration_close_time": "18:00",
                "status": "registration_open",
                "is_public": "true",
                "short_description": "Kurz und klar",
                "description": "Ausführliche öffentliche Beschreibung",
                "address": "Rathausplatz 1",
                "public_meeting_point": "Infostand",
                "contact_name": "Demo Kontakt",
                "contact_email": "kontakt@example.org",
                "briefing": "Sicherheitsbriefing",
                "accessibility_info": "Stufenlos erreichbar",
                "allows_minors": "true",
                "goodiebag_offered": "true",
            },
            follow_redirects=False,
        )
        assert response.status_code == 303
        event_url = response.headers["location"]
        event_id = int(event_url.rsplit("/", 1)[1])
        assert client.get(event_url).status_code == 200
        assert client.get("/admin/briefings").status_code == 200
        volunteer_response = client.post(
            "/admin/ehrenamtliche/neu",
            data={
                "event_id": event_id,
                "first_name": "Demo",
                "last_name": "Admin",
                "email": "admin-created@example.invalid",
                "age_group": "adult",
            },
            follow_redirects=False,
        )
        assert volunteer_response.status_code == 303
        assert volunteer_response.headers["location"].startswith(
            "/admin/ehrenamtliche/"
        )

        team_response = client.post(
            f"/admin/veranstaltungen/{event_id}/bereiche",
            data={"name": "Awareness"},
            follow_redirects=False,
        )
        assert team_response.status_code == 303
        assert team_response.headers["location"] == event_url
        with Session() as db:
            event = db.get(Event, event_id)
            team_id = event.teams[0].id
        material_response = client.post(
            f"/admin/bereiche/{team_id}/materialien",
            data={
                "name": "Funkgerät",
                "quantity_required": 4,
                "quantity_available": 3,
                "unit": "Stück",
                "notes": "Ausgabe beim Infostand",
            },
            follow_redirects=False,
        )
        assert material_response.status_code == 303
        with Session() as db:
            material = db.query(TeamMaterial).one()
            material_id = material.id
            assert material.quantity_required == 4
            assert material.quantity_available == 3
        assert (
            client.post(
                f"/admin/materialien/{material_id}",
                data={
                    "quantity_required": 4,
                    "quantity_available": 4,
                    "notes": "vollständig",
                    "is_active": "true",
                },
                follow_redirects=False,
            ).status_code
            == 303
        )
        assert (
            client.post(
                f"/admin/bereiche/{team_id}/aufgaben",
                data={"name": "Infopoint"},
                follow_redirects=False,
            ).status_code
            == 303
        )
        with Session() as db:
            role_id = db.get(Event, event_id).teams[0].roles[0].id
        assert (
            client.post(
                f"/admin/bereiche/{team_id}",
                data={
                    "name": "Awareness & Info",
                    "description": "Hilft vor Ort",
                    "meeting_point": "Infostand",
                },
                follow_redirects=False,
            ).status_code
            == 303
        )
        assert (
            client.post(
                f"/admin/aufgaben/{role_id}",
                data={
                    "name": "Infopoint Betreuung",
                    "description": "Information",
                    "requirements": "Briefing",
                },
                follow_redirects=False,
            ).status_code
            == 303
        )
        shift_response = client.post(
            f"/admin/veranstaltungen/{event_id}/schichten",
            data={
                "title": "Info Früh",
                "role_id": role_id,
                "starts_at": start.isoformat(),
                "ends_at": (start + timedelta(hours=2)).isoformat(),
                "needed_count": 3,
                "waitlist_capacity": 1,
                "goodiebag_override": "false",
            },
            follow_redirects=False,
        )
        assert shift_response.status_code == 303
        assert shift_response.headers["location"] == event_url
        briefing = client.post(
            f"{event_url}/briefings",
            data={"title": "Briefing", "content": "Treffpunkt Infostand"},
            follow_redirects=False,
        )
        assert briefing.status_code == 303
        assert briefing.headers["location"] == f"{event_url}/briefings"
        with Session() as db:
            shift_id = db.query(Shift).one().id
        assert (
            client.post(
                f"/admin/schichten/{shift_id}/bearbeiten",
                data={
                    "title": "Info Früh aktualisiert",
                    "role_id": role_id,
                    "starts_at": start.isoformat(),
                    "ends_at": (start + timedelta(hours=3)).isoformat(),
                    "needed_count": 4,
                    "waitlist_capacity": 2,
                    "status": "open",
                    "location": "Hauptinfo",
                    "goodiebag_override": "true",
                },
                follow_redirects=False,
            ).status_code
            == 303
        )
        assert (
            client.get(
                f"/admin/veranstaltungen/{event_id}/druck/schichtplan"
            ).status_code
            == 200
        )
        assert (
            client.post(
                f"/admin/veranstaltungen/{event_id}/duplizieren",
                follow_redirects=False,
            ).status_code
            == 303
        )
        with Session() as db:
            assert db.query(Event).count() == 2
            assert db.query(Shift).count() == 2
            assert db.query(TeamMaterial).one().quantity_available == 4
            assert db.query(Volunteer).count() == 1
            assert db.get(Event, event_id).status == EventStatus.registration_open
            assert db.get(Event, event_id).description == (
                "Ausführliche öffentliche Beschreibung"
            )
            assert db.get(Event, event_id).contact_email == "kontakt@example.org"
            assert db.get(Event, event_id).allows_minors is True
            assert db.get(Event, event_id).goodiebag_offered is True
            assert db.get(Event, event_id).start_time_is_set is True
            assert db.get(Event, event_id).end_time_is_set is True
            assert db.get(Shift, shift_id).title == "Info Früh aktualisiert"
            assert db.get(Shift, shift_id).needed_count == 4
            assert db.get(Shift, shift_id).goodiebag_override is True
            duplicated_event = db.query(Event).filter(Event.id != event_id).one()
            assert duplicated_event.goodiebag_offered is True
            assert duplicated_event.shifts[0].goodiebag_override is True
    finally:
        app.dependency_overrides.clear()


def test_event_dates_are_required_while_times_are_optional(tmp_path):
    engine = create_database_engine(f"sqlite:///{tmp_path / 'event-times.db'}")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)

    def override_get_db():
        with Session() as db:
            yield db

    app.dependency_overrides[get_db] = override_get_db
    try:
        client = TestClient(app, headers={"Sec-Fetch-Site": "same-origin"})
        created = client.post(
            "/admin/veranstaltungen/neu",
            data={
                "name": "Ganztägige Veranstaltung",
                "slug": "ganztag",
                "start_date": "2030-05-10",
                "start_time": "",
                "end_date": "2030-05-11",
                "end_time": "",
                "registration_open_date": "2030-05-01",
                "registration_open_time": "",
                "registration_close_date": "2030-05-09",
                "registration_close_time": "",
                "status": "registration_open",
                "is_public": "true",
            },
            follow_redirects=False,
        )
        assert created.status_code == 303
        event_id = int(created.headers["location"].rsplit("/", 1)[1])

        edit_page = client.get(f"/admin/veranstaltungen/{event_id}/bearbeiten")
        public_page = client.get("/veranstaltungen/ganztag")
        assert edit_page.status_code == 200
        assert 'name="start_date" value="2030-05-10"' in edit_page.text
        assert 'name="start_time" value=""' in edit_page.text
        assert 'name="end_date" value="2030-05-11"' in edit_page.text
        assert 'name="end_time" value=""' in edit_page.text
        assert 'name="registration_open_date" value="2030-05-01"' in edit_page.text
        assert 'name="registration_open_time" value=""' in edit_page.text
        assert 'name="registration_close_date" value="2030-05-09"' in edit_page.text
        assert 'name="registration_close_time" value=""' in edit_page.text
        assert public_page.status_code == 200
        assert "10.05.2030" in public_page.text
        assert "11.05.2030" in public_page.text
        assert "00:00" not in public_page.text
        assert "23:59" not in public_page.text

        with Session() as db:
            event = db.get(Event, event_id)
            assert event.starts_at == datetime(2030, 5, 10, 0, 0)
            assert event.ends_at == datetime(2030, 5, 11, 23, 59, 59, 999999)
            assert event.start_time_is_set is False
            assert event.end_time_is_set is False
            assert event.registration_opens_at == datetime(2030, 5, 1, 0, 0)
            assert event.registration_closes_at == datetime(
                2030, 5, 9, 23, 59, 59, 999999
            )
            assert event.registration_open_time_is_set is False
            assert event.registration_close_time_is_set is False

        updated = client.post(
            f"/admin/veranstaltungen/{event_id}/bearbeiten",
            data={
                "name": "Ganztägige Veranstaltung",
                "slug": "ganztag",
                "start_date": "2030-05-10",
                "start_time": "09:30",
                "end_date": "2030-05-11",
                "end_time": "",
                "registration_open_date": "2030-05-01",
                "registration_open_time": "08:30",
                "registration_close_date": "2030-05-09",
                "registration_close_time": "",
                "status": "registration_open",
                "is_public": "true",
            },
            follow_redirects=False,
        )
        assert updated.status_code == 303
        with Session() as db:
            event = db.get(Event, event_id)
            assert event.starts_at == datetime(2030, 5, 10, 9, 30)
            assert event.start_time_is_set is True
            assert event.end_time_is_set is False
            assert event.registration_opens_at == datetime(2030, 5, 1, 8, 30)
            assert event.registration_open_time_is_set is True
            assert event.registration_close_time_is_set is False

        missing_date = client.post(
            "/admin/veranstaltungen/neu",
            data={
                "name": "Fehlendes Datum",
                "slug": "fehlendes-datum",
                "start_date": "2030-05-10",
                "start_time": "08:00",
                "end_date": "",
                "end_time": "17:00",
            },
        )
        assert missing_date.status_code == 422
        assert 'data-error-for="end_date"' in missing_date.text
        assert "Bitte gib ein Enddatum ein." in missing_date.text
        assert 'name="start_time" value="08:00"' in missing_date.text

        invalid_order = client.post(
            "/admin/veranstaltungen/neu",
            data={
                "name": "Ungültige Zeit",
                "slug": "ungueltige-zeit",
                "start_date": "2030-05-10",
                "start_time": "12:00",
                "end_date": "2030-05-10",
                "end_time": "11:00",
            },
        )
        assert invalid_order.status_code == 422
        assert "Das Ende muss nach dem Beginn liegen." in invalid_order.text
        assert 'data-error-for="end_date"' in invalid_order.text

        single_day = client.post(
            "/admin/veranstaltungen/neu",
            data={
                "name": "Eintägige Veranstaltung",
                "slug": "eintag",
                "start_date": "2030-06-01",
                "start_time": "",
                "end_date": "2030-06-01",
                "end_time": "",
                "registration_open_date": "2030-05-01",
                "registration_open_time": "",
                "registration_close_date": "2030-05-31",
                "registration_close_time": "",
            },
            follow_redirects=False,
        )
        assert single_day.status_code == 303

        invalid_registration_order = client.post(
            "/admin/veranstaltungen/neu",
            data={
                "name": "Ungültiges Anmeldefenster",
                "slug": "ungueltiges-anmeldefenster",
                "start_date": "2030-06-01",
                "start_time": "",
                "end_date": "2030-06-01",
                "end_time": "",
                "registration_open_date": "2030-05-15",
                "registration_open_time": "12:00",
                "registration_close_date": "2030-05-15",
                "registration_close_time": "11:00",
            },
        )
        assert invalid_registration_order.status_code == 422
        assert "Das Ende der Anmeldung muss nach deren Beginn liegen." in (
            invalid_registration_order.text
        )
        assert 'data-error-for="registration_close_date"' in (
            invalid_registration_order.text
        )
    finally:
        app.dependency_overrides.clear()


def test_admin_can_delete_only_unused_working_materials(tmp_path):
    engine = create_database_engine(f"sqlite:///{tmp_path / 'delete-material.db'}")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    start = datetime.now(timezone.utc) + timedelta(hours=1)
    with Session() as db:
        event = Event(
            name="Materialtest", slug="materialtest", status=EventStatus.ongoing
        )
        team = Team(event=event, name="Infobereich")
        role = Role(team=team, name="Infopoint")
        used_material = TeamMaterial(
            team=team,
            name="Funkgerät",
            quantity_required=2,
            quantity_available=2,
        )
        unused_material = TeamMaterial(
            team=team,
            name="Unbenutzte Box",
            quantity_required=1,
            quantity_available=1,
        )
        shift = Shift(
            event=event,
            role=role,
            title="Infostand",
            starts_at=start,
            ends_at=start + timedelta(hours=2),
            needed_count=1,
            status=ShiftStatus.open,
        )
        email = "material@example.invalid"
        volunteer = Volunteer(
            event=event,
            first_name="Demo",
            last_name="Material",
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
        db.add_all(
            [
                event,
                team,
                role,
                used_material,
                unused_material,
                shift,
                volunteer,
                assignment,
            ]
        )
        db.commit()
        event_id = event.id
        assignment_id = assignment.id
        used_material_id = used_material.id
        unused_material_id = unused_material.id

    def override_get_db():
        with Session() as db:
            yield db

    app.dependency_overrides[get_db] = override_get_db
    try:
        client = TestClient(app, headers={"Sec-Fetch-Site": "same-origin"})
        assert (
            client.post(
                f"/admin/check-in/{assignment_id}",
                data={"material_ids": str(used_material_id)},
                follow_redirects=False,
            ).status_code
            == 303
        )
        page = client.get(f"/admin/veranstaltungen/{event_id}")
        assert page.status_code == 200
        assert f"/admin/materialien/{unused_material_id}/loeschen" in page.text
        assert f"/admin/materialien/{used_material_id}/loeschen" not in page.text
        assert "besitzt eine Ausgabenhistorie" in page.text
        assert 'data-confirm="Material „Unbenutzte Box“ wirklich löschen?' in page.text

        blocked = client.post(
            f"/admin/materialien/{used_material_id}/loeschen",
            follow_redirects=False,
        )
        assert blocked.status_code == 409
        assert "Nachvollziehbarkeit" in blocked.json()["detail"]

        deleted = client.post(
            f"/admin/materialien/{unused_material_id}/loeschen",
            follow_redirects=False,
        )
        assert deleted.status_code == 303
        assert deleted.headers["location"] == f"/admin/veranstaltungen/{event_id}"
        assert (
            client.post(
                "/admin/materialien/999999/loeschen", follow_redirects=False
            ).status_code
            == 404
        )
        with Session() as db:
            assert db.get(TeamMaterial, unused_material_id) is None
            assert db.get(TeamMaterial, used_material_id) is not None
            assert db.query(CheckInMaterial).count() == 1
            audit = db.query(AuditLog).filter_by(action="team_material.deleted").one()
            assert audit.entity_id == str(unused_material_id)
            assert "Unbenutzte Box" in audit.metadata_json
    finally:
        app.dependency_overrides.clear()
