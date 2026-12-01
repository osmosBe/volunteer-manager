"""HTTP regression tests using a disposable database and local transport doubles."""

import smtplib
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.responses import RedirectResponse
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.config.settings import get_settings
from app.database.session import get_db
from app.main import app
from app.models import (
    Event,
    EventStatus,
    OutboxMessage,
    Shift,
    ShiftStatus,
    SMTPConfiguration,
    Volunteer,
)
from app.services.permissions import bootstrap_permissions
from tests.test_mail_delivery import FakeSMTP, build_mail_database
from tests.test_permission_routes import _role_header
from tests.test_portable_auth import _configure_oidc


@pytest.fixture
def local_app(monkeypatch, tmp_path):
    session_factory = build_mail_database(tmp_path)
    with session_factory() as db:
        bootstrap_permissions(db)
        db.commit()

    def local_db():
        with session_factory() as db:
            yield db

    monkeypatch.setitem(app.dependency_overrides, get_db, local_db)
    monkeypatch.setenv("AUTH_MODE", "easyauth")
    monkeypatch.setenv("APP_BASE_URL", "https://volunteer.example.org")
    get_settings.cache_clear()
    client = TestClient(
        app,
        base_url="https://volunteer.example.org",
        headers={"Sec-Fetch-Site": "same-origin"},
    )
    try:
        yield client, session_factory
    finally:
        client.close()
        get_settings.cache_clear()


@pytest.mark.parametrize("origin", ["default", "https://join.example.org"])
def test_registration_verification_through_smtp_retry(local_app, monkeypatch, origin):
    client, session_factory = local_app
    monkeypatch.setenv("MAIL_LINK_ALLOWED_HOSTS", "join.example.org")
    get_settings.cache_clear()
    headers = _role_header("Volunteer.Admin")
    domain_path = "/admin/outbox/mail-domain"
    selection = client.post(
        domain_path, headers=headers, data={"origin": origin}, follow_redirects=False
    )
    assert selection.status_code == 303
    expected_base = get_settings().app_base_url if origin == "default" else origin
    delivered = []

    class OfflineSMTP(FakeSMTP):
        def send_message(self, message):
            raise smtplib.SMTPDataError(451, b"Temporary rejection")

    monkeypatch.setattr("app.services.mail_delivery.smtplib.SMTP", OfflineSMTP)
    with session_factory() as db:
        event = Event(
            name="Mail Test",
            slug="mail-test",
            is_public=True,
            status=EventStatus.registration_open,
        )
        start = datetime.now(timezone.utc) + timedelta(days=1)
        shift = Shift(
            event=event,
            title="Info",
            starts_at=start,
            ends_at=start + timedelta(hours=1),
            needed_count=1,
            status=ShiftStatus.open,
        )
        db.add_all(
            [
                shift,
                SMTPConfiguration(
                    host="smtp.example.org",
                    from_email="sender@example.org",
                    enabled=True,
                ),
            ]
        )
        db.commit()
        shift_id = shift.id

    response = client.post(
        "/veranstaltungen/mail-test/anmeldung",
        data={
            "first_name": "Alex",
            "last_name": "Beispiel",
            "email": "alex@example.org",
            "birth_date": "1990-01-01",
            "contact_consent": "true",
            "shift_ids": str(shift_id),
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert (
        response.headers["location"] == "/veranstaltungen/mail-test/anmeldung/eingang"
    )
    with session_factory() as db:
        queued = db.scalars(select(OutboxMessage)).one()
        assert queued.kind == "email_verification"
        assert queued.sent_at is None
        assert queued.last_error == "SMTPDataError"
        assert queued.attempted_at is None
        (expected_edit_url,) = (
            line
            for line in queued.body.splitlines()
            if line.startswith(f"{expected_base}/anmeldung/")
            and line.endswith("/bestaetigung")
        )
        message_id = queued.id

    monkeypatch.setattr("app.services.mail_delivery.smtplib.SMTP", FakeSMTP)
    monkeypatch.setattr(FakeSMTP, "sent_messages", delivered)
    send_path = f"/admin/outbox/{message_id}/senden"
    reset = client.post(
        domain_path, headers=headers, data={"origin": "default"}, follow_redirects=False
    )
    assert reset.status_code == 303
    retry = client.post(send_path, headers=headers, follow_redirects=False)
    assert retry.status_code == 303
    duplicate = client.post(send_path, headers=headers, follow_redirects=False)
    assert duplicate.status_code == 422

    (mail,) = delivered
    assert mail["To"] == "alex@example.org"
    assert mail["Subject"] == "E-Mail für Mail Test bestätigen"
    (verification_url,) = (
        line
        for line in mail.get_content().splitlines()
        if line.startswith(f"{expected_base}/anmeldung/email-bestaetigen/")
    )
    with session_factory() as db:
        queued = db.get(OutboxMessage, message_id)
        assert queued.sent_at is not None
        assert queued.last_error is None
        assert db.get(Volunteer, queued.volunteer_id).email_verified_at is None

    assert expected_edit_url in mail.get_content().splitlines()
    assert client.get(expected_edit_url).status_code == 200
    assert client.get(verification_url).status_code == 200
    assert client.get(verification_url).status_code == 404
    with session_factory() as db:
        assert db.scalars(select(Volunteer)).one().email_verified_at is not None


def test_oidc_session_through_login_callback_and_logout(local_app, monkeypatch):
    client, _ = local_app
    _configure_oidc(monkeypatch)

    class LocalProvider:
        async def authorize_redirect(
            self, request, callback_url, *, nonce, code_verifier
        ):
            assert callback_url == "https://volunteer.example.org/auth/callback"
            self.nonce = nonce
            self.verifier = code_verifier
            return RedirectResponse("https://identity.example.org/authorize")

        async def authorize_access_token(self, request, *, code_verifier):
            assert request.query_params["code"] == "local-code"
            assert code_verifier == self.verifier
            return {"id_token": "local-id-token"}

        async def parse_id_token(self, token, *, nonce):
            assert token["id_token"] == "local-id-token"
            assert nonce == self.nonce
            return {"sub": "local-user", "roles": ["Volunteer.Admin"]}

    provider = LocalProvider()
    monkeypatch.setattr("app.auth.oidc._oauth_client", lambda settings: provider)
    assert client.get("/admin/permissions").status_code == 401
    login = client.get("/auth/login", follow_redirects=False)
    assert login.headers["location"] == "https://identity.example.org/authorize"
    callback = client.get("/auth/callback?code=local-code", follow_redirects=False)
    assert callback.status_code == 303
    assert callback.headers["location"] == "/admin"
    assert client.get("/admin/permissions").status_code == 200
    logout = client.get("/auth/logout", follow_redirects=False)
    assert logout.headers["location"] == "/"
    assert client.get("/admin/permissions").status_code == 401


def test_private_receipt_and_explicit_mailbox_recovery(local_app, monkeypatch):
    client, sessions = local_app
    delivered = []
    monkeypatch.setattr("app.services.mail_delivery.smtplib.SMTP", FakeSMTP)
    monkeypatch.setattr(FakeSMTP, "sent_messages", delivered)
    with sessions.begin() as db:
        event = Event(
            name="Linktest",
            slug="linktest",
            is_public=True,
            status=EventStatus.registration_open,
        )
        start = datetime.now(timezone.utc) + timedelta(days=1)
        shift = Shift(
            event=event,
            title="Info",
            starts_at=start,
            ends_at=start + timedelta(hours=1),
            needed_count=3,
            status=ShiftStatus.open,
        )
        db.add_all(
            [
                shift,
                SMTPConfiguration(
                    host="smtp.example.org",
                    from_email="sender@example.org",
                    enabled=True,
                ),
            ]
        )
        db.flush()
        shift_id = shift.id

    form = {
        "first_name": "Alex",
        "last_name": "Beispiel",
        "email": "alex@example.org",
        "birth_date": "1990-01-01",
        "contact_consent": "true",
        "shift_ids": str(shift_id),
    }
    registration = "/veranstaltungen/linktest/anmeldung"
    first = client.post(registration, data=form, follow_redirects=False)
    duplicate = client.post(
        registration,
        data={**form, "email": "  Alex@Example.org  ", "first_name": "Anderer"},
        follow_redirects=False,
    )
    assert first.status_code == duplicate.status_code == 303
    assert (
        first.headers["location"]
        == duplicate.headers["location"]
        == registration + "/eingang"
    )
    assert len(delivered) == 1
    (old_url,) = (
        line
        for line in delivered[0].get_content().splitlines()
        if line.endswith("/bestaetigung")
    )
    path = "/veranstaltungen/linktest/verwaltungslink"
    unknown = client.post(path, data={"email": "else@example.org"})
    known = client.post(path, data={"email": form["email"]})
    again = client.post(path, data={"email": form["email"]})
    assert unknown.status_code == known.status_code == again.status_code == 200
    assert known.text == unknown.text == again.text
    assert len(delivered) == 2 and delivered[1]["To"] == form["email"]
    (activation,) = (
        line
        for line in delivered[1].get_content().splitlines()
        if line.startswith("https://")
    )
    assert activation.startswith(
        "https://volunteer.example.org/anmeldung/verwaltungslink/"
    )
    assert client.get(activation).status_code == 200
    assert client.get(old_url).status_code == 200
    redeemed = client.post(activation, follow_redirects=False)
    assert redeemed.status_code == 303
    assert client.get(redeemed.headers["location"]).status_code == 200
    assert client.get(old_url).status_code == 404
    assert client.post(activation).status_code == 404
    with sessions() as db:
        volunteer = db.scalars(select(Volunteer)).one()
        assert volunteer.first_name == "Alex" and len(volunteer.assignments) == 1
