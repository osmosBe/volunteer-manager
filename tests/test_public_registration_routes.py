import re
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app.database.base import Base
from app.database.session import create_database_engine, get_db
from app.main import app
from app.models import (
    Event,
    EventStatus,
    OutboxMessage,
    Role,
    Shift,
    ShiftStatus,
    Team,
    Volunteer,
)


class _PageAssets(HTMLParser):
    def __init__(self):
        super().__init__()
        self.urls = []

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "script" and attributes.get("src"):
            self.urls.append(attributes["src"])
        if tag == "link" and "stylesheet" in attributes.get("rel", "").lower().split():
            self.urls.append(attributes["href"])


def test_public_registration_and_cancellation_flow(tmp_path):
    engine = create_database_engine(f"sqlite:///{tmp_path / 'public-flow.db'}")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    start = datetime.now(timezone.utc) + timedelta(days=1)
    with Session() as db:
        event = Event(
            name="Volunteer Test",
            slug="volunteer-test",
            is_public=True,
            status=EventStatus.registration_open,
        )
        shift = Shift(
            event=event,
            title="Infopoint",
            starts_at=start,
            ends_at=start + timedelta(hours=2),
            needed_count=2,
            status=ShiftStatus.open,
        )
        db.add_all([event, shift])
        db.commit()
        shift_id = shift.id

    def override_get_db():
        with Session() as db:
            yield db

    app.dependency_overrides[get_db] = override_get_db
    try:
        client = TestClient(app, headers={"Sec-Fetch-Site": "same-origin"})
        assert client.get("/").status_code == 200
        event_page = client.get("/veranstaltungen/volunteer-test")
        assert event_page.status_code == 200
        assert (
            f"/veranstaltungen/volunteer-test/anmeldung?shift_id={shift_id}#registration-form"
            in event_page.text
        )
        direct_registration = client.get(
            f"/veranstaltungen/volunteer-test/anmeldung?shift_id={shift_id}"
        )
        assert direct_registration.status_code == 200
        assert re.search(
            rf'id="shift-{shift_id}"[^>]*checked', direct_registration.text
        )
        assert (
            client.get("/veranstaltungen/volunteer-test/anmeldung").status_code == 200
        )
        assert (
            "Zusammenfassung vor dem Absenden"
            in client.get("/veranstaltungen/volunteer-test/anmeldung").text
        )
        valid_form = client.get("/veranstaltungen/volunteer-test/anmeldung")
        assert "data-form-error-summary" not in valid_form.text
        registration_assets = _PageAssets()
        registration_assets.feed(valid_form.text)
        assert registration_assets.urls.index(
            "/static/js/forms.js"
        ) < registration_assets.urls.index("/static/js/registration-form.js")
        for field_name, max_length in {
            "first_name": 100,
            "last_name": 100,
            "email": 255,
            "phone": 50,
            "pronouns": 100,
        }.items():
            assert re.search(
                rf'<input(?=[^>]*name="{field_name}")'
                rf'(?=[^>]*maxlength="{max_length}")[^>]*>',
                valid_form.text,
            )
        missing_required = client.post(
            "/veranstaltungen/volunteer-test/anmeldung",
            data={
                "first_name": "",
                "last_name": "Muster",
                "email": "alex@example.org",
                "birth_date": "1990-01-01",
                "contact_consent": "true",
                "shift_ids": str(shift_id),
            },
        )
        assert missing_required.status_code == 422
        assert "Bitte überprüfe deine Eingaben." in missing_required.text
        assert 'data-error-for="first_name"' in missing_required.text
        assert 'href="#first_name"' in missing_required.text
        assert 'id="first_name"' in missing_required.text
        assert 'aria-invalid="true"' in missing_required.text
        assert 'aria-describedby="first_name-error"' in missing_required.text
        assert 'data-field-error-for="first_name"' in missing_required.text
        invalid_email = client.post(
            "/veranstaltungen/volunteer-test/anmeldung",
            data={
                "first_name": "<script>alert(1)</script>",
                "last_name": "Muster",
                "email": "keine-adresse",
                "birth_date": "1990-01-01",
                "contact_consent": "true",
                "shift_ids": str(shift_id),
            },
        )
        assert invalid_email.status_code == 422
        assert 'data-error-for="email"' in invalid_email.text
        assert 'href="#email"' in invalid_email.text
        assert 'aria-describedby="email-help email-error"' in invalid_email.text
        assert 'value="&lt;script&gt;alert(1)&lt;/script&gt;"' in invalid_email.text
        assert 'value="<script>alert(1)</script>"' not in invalid_email.text
        too_long = client.post(
            "/veranstaltungen/volunteer-test/anmeldung",
            data={
                "first_name": "A" * 101,
                "last_name": "Muster",
                "email": "alex@example.org",
                "birth_date": "1990-01-01",
                "contact_consent": "true",
                "shift_ids": str(shift_id),
            },
        )
        assert too_long.status_code == 422
        assert 'data-error-for="first_name"' in too_long.text
        assert "maximal 100 Zeichen" in too_long.text
        invalid = client.post(
            "/veranstaltungen/volunteer-test/anmeldung",
            data={
                "first_name": "Alex",
                "last_name": "Muster",
                "email": "alex@example.org",
                "birth_date": "kein-datum",
                "contact_consent": "true",
                "shift_ids": str(shift_id),
            },
        )
        assert invalid.status_code == 422
        assert "Bitte gib ein gültiges Geburtsdatum an." in invalid.text
        assert "data-server-error" in invalid.text
        assert "Bitte überprüfe deine Eingaben." in invalid.text
        assert 'data-error-for="birth_date"' in invalid.text
        assert 'name="first_name" value="Alex"' in invalid.text
        assert 'name="last_name" value="Muster"' in invalid.text
        assert 'name="email" value="alex@example.org"' in invalid.text
        assert 'name="birth_date" value="kein-datum"' in invalid.text
        assert re.search(rf'id="shift-{shift_id}"[^>]*checked', invalid.text)
        assert 'id="contact_consent"' in invalid.text
        assert re.search(r'id="contact_consent"[^>]*checked', invalid.text)
        response = client.post(
            "/veranstaltungen/volunteer-test/anmeldung",
            data={
                "first_name": "Alex",
                "last_name": "Muster",
                "email": "alex@example.org",
                "birth_date": "1990-01-01",
                "contact_consent": "true",
                "shift_ids": str(shift_id),
            },
            follow_redirects=False,
        )
        assert response.status_code == 303
        assert response.headers["cache-control"] == "no-store"
        assert (
            response.headers["location"]
            == "/veranstaltungen/volunteer-test/anmeldung/eingang"
        )
        receipt = client.get(response.headers["location"])
        assert "Verwaltungslink erneut anfordern" in receipt.text
        assert "/bestaetigung" not in receipt.text and "Infopoint" not in receipt.text
        with Session() as db:
            queued = db.scalars(
                select(OutboxMessage).where(OutboxMessage.kind == "email_verification")
            ).one()
            confirmation_url = re.search(
                r"(/anmeldung/[A-Za-z0-9_-]+/bestaetigung)", queued.body
            ).group(1)
        confirmation = client.get(confirmation_url)
        assert confirmation.status_code == 200
        assert confirmation.headers["cache-control"] == "no-store"
        assert confirmation.headers["referrer-policy"] == "no-referrer"
        assets = _PageAssets()
        assets.feed(confirmation.text)
        assert all(url.startswith("/static/") for url in assets.urls)
        for filename in ("bootstrap.min.css", "bootstrap.bundle.min.js"):
            url = f"/static/vendor/bootstrap-5.3.3/{filename}"
            assert url in assets.urls
            asset = client.get(url)
            assert asset.status_code == 200
            assert b"Bootstrap" in asset.content
        assert "Infopoint" in confirmation.text
        assert "Bitte bestätige deine E-Mail-Adresse" in confirmation.text
        qr_path = f"/anmeldung/{confirmation_url.split('/')[2]}/zuteilungen/1/qr.svg"
        assert "Teilnahme angefragt" in confirmation.text
        assert qr_path not in confirmation.text
        assert client.get(qr_path).status_code == 404
        assert client.get("/admin/zuteilungen/1/qr.svg").status_code == 404
        assert "Jetzt einchecken" not in client.get("/admin/check-in/scan/1").text
        print_path = "/admin/veranstaltungen/1/druck"
        assert "Alex" not in client.get(f"{print_path}/check-in").text
        assert "Alex" not in client.get(f"{print_path}/qr-check-in").text
        with Session() as db:
            verification_message = db.scalar(
                select(OutboxMessage).where(OutboxMessage.kind == "email_verification")
            )
            token_match = re.search(
                r"email-bestaetigen/([A-Za-z0-9_-]+)", verification_message.body
            )
            assert token_match is not None
        verified = client.get(f"/anmeldung/email-bestaetigen/{token_match.group(1)}")
        assert verified.status_code == 200
        assert "E-Mail-Adresse bestätigt" in verified.text
        after_verification = client.get(confirmation_url).text
        assert "Deine E-Mail-Adresse ist bestätigt" in after_verification
        assert (
            "Teilnahme angefragt" in after_verification
            and qr_path not in after_verification
        )
        assert "Teilnahme ist angefragt" in verified.text
        # The manager decision itself is exercised by the participation workflow tests.
        with Session() as db:
            record = db.scalars(select(Volunteer)).one()
            record.participation_confirmed_at = datetime.now(timezone.utc)
            db.commit()
        assert qr_path in client.get(confirmation_url).text
        qr_response = client.get(qr_path)
        assert qr_response.status_code == 200
        assert qr_response.headers["content-type"].startswith("image/svg+xml")
        assert qr_response.headers["cache-control"] == "no-store"
        assert b"alex@example.org" not in qr_response.content
        assert client.get("/admin/zuteilungen/1/qr.svg").status_code == 200
        assert "Alex" in client.get(f"{print_path}/check-in").text
        assert "Alex" in client.get(f"{print_path}/qr-check-in").text
        assert (
            client.get(
                f"/anmeldung/email-bestaetigen/{token_match.group(1)}"
            ).status_code
            == 404
        )
        edit = client.get(f"/anmeldung/{confirmation_url.split('/')[2]}/bearbeiten")
        assert edit.status_code == 200
        assert "Alex" in edit.text
        assert re.search(
            r'<input(?=[^>]*name="phone")(?=[^>]*maxlength="50")[^>]*>',
            edit.text,
        )
        assignment_id = 1
        token = confirmation_url.split("/")[2]
        invalid_edit = client.post(
            f"/anmeldung/{token}/bearbeiten",
            data={
                "first_name": "Geändert",
                "last_name": "Muster",
                "email": "weiterhin-keine-adresse",
                "birth_date": "1990-01-01",
                "contact_consent": "true",
                "shift_ids": str(shift_id),
            },
        )
        assert invalid_edit.status_code == 422
        assert "Bitte überprüfe deine Eingaben." in invalid_edit.text
        assert 'data-error-for="email"' in invalid_edit.text
        assert 'name="first_name" value="Geändert"' in invalid_edit.text
        assert 'name="email" value="weiterhin-keine-adresse"' in invalid_edit.text
        saved = client.post(
            f"/anmeldung/{token}/bearbeiten",
            data={
                "first_name": "Alex",
                "last_name": "Muster",
                "email": "alex@example.org",
                "birth_date": "1990-01-01",
                "contact_consent": "true",
                "shift_ids": str(shift_id),
            },
            follow_redirects=False,
        )
        assert saved.status_code == 303
        assert saved.next_request.url == client.base_url.join(confirmation_url)
        cancelled = client.post(
            f"/anmeldung/{token}/zuteilungen/{assignment_id}/stornieren",
            follow_redirects=False,
        )
        assert cancelled.status_code == 303
        assert cancelled.next_request.url == client.base_url.join(confirmation_url)
        assert "Storniert" in client.get(confirmation_url).text
        assert client.get(f"/anmeldung/{token}/zuteilungen/1/qr.svg").status_code == 404
    finally:
        app.dependency_overrides.clear()


def test_public_event_content_and_shift_filters(tmp_path):
    engine = create_database_engine(f"sqlite:///{tmp_path / 'filters.db'}")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    start = (datetime.now(timezone.utc) + timedelta(days=2)).replace(
        hour=10, minute=0, second=0, microsecond=0
    )
    with Session() as db:
        event = Event(
            name="Filterbare Veranstaltung",
            slug="filterbar",
            short_description="Gemeinsam helfen",
            description="Ausführliche Beschreibung",
            briefing="Briefing um 14 Uhr",
            accessibility_info="Stufenlos",
            is_public=True,
            status=EventStatus.registration_open,
        )
        info_team = Team(event=event, name="Info")
        parade_team = Team(event=event, name="Parade")
        info_role = Role(team=info_team, name="Infostand")
        parade_role = Role(team=parade_team, name="Ordner:in")
        db.add_all(
            [
                event,
                info_team,
                parade_team,
                Shift(
                    event=event,
                    role=info_role,
                    title="Info Früh",
                    starts_at=start,
                    ends_at=start + timedelta(hours=2),
                    needed_count=2,
                    status=ShiftStatus.open,
                ),
                Shift(
                    event=event,
                    role=parade_role,
                    title="Parade Spät",
                    starts_at=start + timedelta(hours=4),
                    ends_at=start + timedelta(hours=6),
                    needed_count=2,
                    status=ShiftStatus.open,
                ),
            ]
        )
        db.commit()
        info_team_id = info_team.id

    def override_get_db():
        with Session() as db:
            yield db

    app.dependency_overrides[get_db] = override_get_db
    try:
        client = TestClient(app, headers={"Sec-Fetch-Site": "same-origin"})
        page = client.get(f"/veranstaltungen/filterbar?team_id={info_team_id}")
        assert page.status_code == 200
        assert "Ausführliche Beschreibung" in page.text
        assert "Briefing um 14 Uhr" in page.text
        assert "Info Früh" in page.text
        assert "Parade Spät" not in page.text
        day = start.date().isoformat()
        registration = client.get(
            f"/veranstaltungen/filterbar/anmeldung?day={day}&available_only=true"
        )
        assert registration.status_code == 200
        assert "Info Früh" in registration.text
        assert "Parade Spät" in registration.text

        for path in [
            "/veranstaltungen/filterbar",
            "/veranstaltungen/filterbar/anmeldung",
        ]:
            empty_filters = client.get(
                path,
                params={
                    "team_id": "",
                    "day": "",
                    "time_from": "",
                    "time_to": "",
                    "available_only": "",
                },
            )
            assert empty_filters.status_code == 200
            assert "Info Früh" in empty_filters.text
            assert "Parade Spät" in empty_filters.text

        combined = client.get(
            "/veranstaltungen/filterbar",
            params={
                "day": day,
                "time_from": "13:00",
                "time_to": "17:00",
                "available_only": "true",
            },
        )
        assert combined.status_code == 200
        assert "Info Früh" not in combined.text
        assert "Parade Spät" in combined.text
        assert f'name="day" value="{day}"' in combined.text
        assert 'name="time_from" value="13:00"' in combined.text
        assert 'name="time_to" value="17:00"' in combined.text
        assert 'name="available_only" value="true" checked' in combined.text
        assert 'href="/veranstaltungen/filterbar">zurücksetzen</a>' in combined.text

        registration_combined = client.get(
            "/veranstaltungen/filterbar/anmeldung",
            params={
                "day": day,
                "time_from": "13:00",
                "time_to": "17:00",
                "available_only": "true",
            },
        )
        assert registration_combined.status_code == 200
        assert "Info Früh" not in registration_combined.text
        assert "Parade Spät" in registration_combined.text
        assert f'name="day" value="{day}"' in registration_combined.text
        assert 'href="/veranstaltungen/filterbar/anmeldung">zurücksetzen</a>' in (
            registration_combined.text
        )

        for params, message in [
            ({"team_id": "invalid"}, "Der Arbeitsbereich ist ungültig."),
            ({"day": "2026-99-99"}, "Der Tag ist ungültig."),
            ({"time_from": "29:00"}, "Die Startzeit ist ungültig."),
            (
                {"available_only": "perhaps"},
                "Der Verfügbarkeitsfilter ist ungültig.",
            ),
        ]:
            invalid_filter = client.get("/veranstaltungen/filterbar", params=params)
            assert invalid_filter.status_code == 422
            assert message in invalid_filter.text
            assert "Bitte überprüfe deine Eingaben." in invalid_filter.text

        invalid_shift = client.get(
            "/veranstaltungen/filterbar/anmeldung",
            params={"shift_id": "invalid"},
        )
        assert invalid_shift.status_code == 422
        assert "Die ausgewählte Schicht ist ungültig." in invalid_shift.text
        assert "Bitte überprüfe deine Eingaben." in invalid_shift.text
    finally:
        app.dependency_overrides.clear()
