import smtplib
import ssl

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app.config.settings import get_settings
from app.database.base import Base
from app.database.session import create_database_engine, get_db
from app.main import app
from app.models import (
    AgeGroup,
    Event,
    EventStatus,
    MailTemplate,
    OutboxMessage,
    SMTPConfiguration,
    Volunteer,
)
from app.models.core import utcnow
from app.services.mail_delivery import (
    MailDeliveryError,
    send_outbox_message,
    send_pending_automatic_messages,
)
from app.services.mail_templates import queue_templated_mail
from app.services.volunteers import deterministic_email_hash


class FakeSMTP:
    sent_messages = []

    def __init__(self, host, port, timeout):
        self.host = host
        self.port = port
        self.timeout = timeout

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False

    def starttls(self, *, context):
        assert context.verify_mode == ssl.CERT_REQUIRED
        assert context.check_hostname

    def login(self, username, password):
        assert username == "mailer"
        assert password == "secret"

    def send_message(self, message):
        self.sent_messages.append(message)


def build_mail_database(tmp_path):
    engine = create_database_engine(f"sqlite:///{tmp_path / 'mail.db'}")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)


def add_message(db):
    event = Event(name="Mail Test", slug="mail-test", status=EventStatus.draft)
    email = "recipient@example.org"
    volunteer = Volunteer(
        event=event,
        first_name="Mail",
        last_name="Test",
        email=email,
        email_normalized=email,
        email_hash=deterministic_email_hash(email),
        age_group=AgeGroup.adult,
    )
    message = OutboxMessage(
        volunteer_id=0,
        kind="test",
        subject="Testnachricht",
        body="Hallo",
        recipient_email=email,
    )
    db.add_all([event, volunteer])
    db.flush()
    message.volunteer_id = volunteer.id
    db.add(message)
    db.commit()
    return message


def test_smtp_configuration_is_admin_managed_without_password_field(
    monkeypatch, tmp_path
):
    Session = build_mail_database(tmp_path)
    monkeypatch.setenv("SMTP_PASSWORD", "secret")
    get_settings.cache_clear()

    def override_get_db():
        with Session() as db:
            yield db

    app.dependency_overrides[get_db] = override_get_db
    try:
        response = TestClient(app, headers={"Sec-Fetch-Site": "same-origin"}).post(
            "/admin/einstellungen/smtp",
            data={
                "host": "smtp.example.org",
                "port": 587,
                "username": "mailer",
                "from_email": "volunteer@example.org",
                "from_name": "Volunteer Team",
                "use_starttls": "true",
                "enabled": "true",
            },
            follow_redirects=False,
        )
        assert response.status_code == 303
        with Session() as db:
            configuration = db.query(SMTPConfiguration).one()
            assert configuration.host == "smtp.example.org"
            assert configuration.enabled is True
            assert not hasattr(configuration, "password")
    finally:
        app.dependency_overrides.clear()
        monkeypatch.delenv("SMTP_PASSWORD")
        get_settings.cache_clear()


@pytest.mark.parametrize(
    ("mode", "port"), [("starttls", 587), ("smtps", 465), ("plain", 25)]
)
def test_outbox_delivery_uses_configured_smtp_mode_and_password(
    monkeypatch, tmp_path, mode, port
):
    Session = build_mail_database(tmp_path)
    monkeypatch.setenv("SMTP_PASSWORD", "secret")
    get_settings.cache_clear()
    tls_modes = []

    class Relay(FakeSMTP):
        def starttls(self, *, context):
            super().starttls(context=context)
            tls_modes.append("starttls")

    class TLSRelay(Relay):
        def __init__(self, host, port, timeout, *, context):
            super().__init__(host, port, timeout)
            assert context.verify_mode == ssl.CERT_REQUIRED
            assert context.check_hostname
            tls_modes.append("smtps")

    monkeypatch.setattr(smtplib, "SMTP", Relay)
    monkeypatch.setattr(smtplib, "SMTP_SSL", TLSRelay)
    FakeSMTP.sent_messages.clear()
    with Session() as db:
        db.add(
            SMTPConfiguration(
                host="smtp.example.org",
                port=port,
                username="mailer",
                from_email="volunteer@example.org",
                from_name="Volunteer Team",
                use_starttls=mode == "starttls",
                use_ssl=mode == "smtps",
                enabled=True,
            )
        )
        message = add_message(db)
        send_outbox_message(db, message)
        assert tls_modes == ([] if mode == "plain" else [mode])
        assert message.sent_at is not None
        assert len(FakeSMTP.sent_messages) == 1
        assert FakeSMTP.sent_messages[0]["To"] == "recipient@example.org"
    monkeypatch.delenv("SMTP_PASSWORD")
    get_settings.cache_clear()


def test_enabled_smtp_automatically_sends_pending_verification(monkeypatch, tmp_path):
    Session = build_mail_database(tmp_path)
    monkeypatch.setenv("SMTP_PASSWORD", "secret")
    get_settings.cache_clear()
    monkeypatch.setattr("app.services.mail_delivery.smtplib.SMTP", FakeSMTP)
    FakeSMTP.sent_messages.clear()
    with Session() as db:
        db.add(
            SMTPConfiguration(
                host="smtp.example.org",
                port=587,
                username="mailer",
                from_email="volunteer@example.org",
                from_name="Volunteer Team",
                use_starttls=True,
                enabled=True,
            )
        )
        message = add_message(db)
        message.kind = "email_verification"
        db.commit()

        message.delivery_mode = "automatic"
        db.commit()
        send_pending_automatic_messages(db, message.volunteer_id)

        db.refresh(message)
        assert message.sent_at is not None
        assert len(FakeSMTP.sent_messages) == 1
    monkeypatch.delenv("SMTP_PASSWORD")
    get_settings.cache_clear()


def test_admin_can_edit_template_and_disable_an_outbox_flow(tmp_path):
    Session = build_mail_database(tmp_path)

    def override_get_db():
        with Session() as db:
            yield db

    app.dependency_overrides[get_db] = override_get_db
    try:
        client = TestClient(app, headers={"Sec-Fetch-Site": "same-origin"})
        page = client.get("/admin/einstellungen/mail-templates")
        assert page.status_code == 200
        assert "Mailvorlagen" in page.text
        assert "Nach einer öffentlichen Anmeldung" in page.text
        response = client.post(
            "/admin/einstellungen/mail-templates/registration_updated",
            data={
                "subject_template": "Update für {event_name}",
                "body_template": "Hallo {first_name}, das ist der neue Text.",
                "delivery_mode": "disabled",
            },
            follow_redirects=False,
        )
        assert response.status_code == 303
        with Session() as db:
            template = (
                db.query(MailTemplate).filter_by(key="registration_updated").one()
            )
            assert template.delivery_mode == "disabled"
            message = add_message(db)
            volunteer = db.get(Volunteer, message.volunteer_id)
            assert queue_templated_mail(db, volunteer, "registration_updated") is None
    finally:
        app.dependency_overrides.clear()


def test_committed_reservation_prevents_duplicate_submission(tmp_path, monkeypatch):
    Session = build_mail_database(tmp_path)
    deliveries = []

    class ConcurrentSMTP(FakeSMTP):
        def send_message(self, email):
            with Session() as competing:
                row = competing.get(OutboxMessage, message_id)
                with pytest.raises(MailDeliveryError):
                    send_outbox_message(competing, row)
            deliveries.append(email)

    monkeypatch.setattr("app.services.mail_delivery.smtplib.SMTP", ConcurrentSMTP)
    with Session() as db:
        db.add(
            SMTPConfiguration(
                host="smtp.example.org", from_email="test@example.org", enabled=True
            )
        )
        row = add_message(db)
        message_id = row.id
        send_outbox_message(db, row)
        assert row.sent_at is not None
        assert row.attempted_via == "smtp"
        assert len(deliveries) == 1


@pytest.mark.parametrize("quit_fails", [False, True])
def test_uncertain_smtp_attempt_stays_reserved(tmp_path, monkeypatch, quit_fails):
    Session = build_mail_database(tmp_path)
    attempts = []

    class InterruptedSMTP(FakeSMTP):
        def __exit__(self, exc_type, exc, traceback):
            if quit_fails:
                raise smtplib.SMTPResponseException(500, b"Unexpected QUIT response")
            return False

        def send_message(self, email):
            attempts.append(email)
            raise smtplib.SMTPServerDisconnected("connection lost")

    monkeypatch.setattr("app.services.mail_delivery.smtplib.SMTP", InterruptedSMTP)
    with Session() as db:
        db.add(
            SMTPConfiguration(
                host="smtp.example.org", from_email="test@example.org", enabled=True
            )
        )
        row = add_message(db)
        row.delivery_mode = "automatic"
        db.commit()
        with pytest.raises(MailDeliveryError):
            send_outbox_message(db, row)
        assert row.sent_at is None
        assert row.attempted_at is not None
        assert row.last_error == "SMTPServerDisconnected"
        send_pending_automatic_messages(db, row.volunteer_id)
        with pytest.raises(MailDeliveryError):
            send_outbox_message(db, row)
        assert len(attempts) == 1


def test_anonymized_recipient_cannot_receive_a_pending_snapshot(tmp_path, monkeypatch):
    Session = build_mail_database(tmp_path)
    monkeypatch.setattr("app.services.mail_delivery.smtplib.SMTP", FakeSMTP)
    FakeSMTP.sent_messages.clear()
    with Session() as db:
        db.add(
            SMTPConfiguration(
                host="smtp.example.org", from_email="test@example.org", enabled=True
            )
        )
        row = add_message(db)
        volunteer = db.get(Volunteer, row.volunteer_id)
        volunteer.anonymized_at = utcnow()
        row.delivery_mode = "automatic"
        db.commit()
        send_pending_automatic_messages(db, row.volunteer_id)
        with pytest.raises(MailDeliveryError):
            send_outbox_message(db, row)
        assert not FakeSMTP.sent_messages
        assert row.attempted_at is None
        assert row.sent_at is None


def test_smtp_only_attaches_blank_form_for_guardian_request(monkeypatch, tmp_path):
    from tests.test_guardian_consent import PDF

    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    FakeSMTP.sent_messages.clear()
    with build_mail_database(tmp_path)() as db:
        db.add(
            SMTPConfiguration(
                host="relay.invalid",
                port=25,
                use_starttls=False,
                from_email="team@example.org",
                enabled=True,
            )
        )
        guardian = add_message(db)
        guardian.kind = "guardian_consent"
        guardian.blank_guardian_form = PDF
        guardian.html_body = "<p>Einwilligung</p>"
        db.commit()
        send_outbox_message(db, guardian)
        (mail,) = FakeSMTP.sent_messages
        (attachment,) = mail.iter_attachments()
        assert attachment.get_content_type() == "application/pdf"
        assert attachment.get_payload(decode=True) == PDF
        assert mail.get_body().get_content_type() == "text/html"
