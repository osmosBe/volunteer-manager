from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier

import pytest
from sqlalchemy import select

from app.models import Event, FutureContact, OutboxMessage, Volunteer
from app.models.core import utcnow
from app.models.future_contact import ContactSubmission
from app.services.contact_mail import queue_contact_mail
from app.services.future_contacts import (
    CONSENT_TEXT,
    contact_ids_losing_source,
    contact_policy,
    contact_url,
    reassign_contact_sources,
    withdraw_address,
)
from app.services.mail_delivery import (
    MailDeliveryError,
    _reserve_delivery,
    send_outbox_message,
)
from app.services.registrations import (
    issue_email_verification_token,
    verify_email_token,
)
from tests.test_mail_delivery import build_mail_database


def volunteer(db, email, slug, opt=True):
    v = Volunteer(
        event=Event(name="Fiktives Event", slug=slug),
        email=email,
        email_normalized=email,
        email_hash="fixture",
        first_name="Demo",
        last_name="Person",
        pronouns="sie/ihr",
        future_contact_consent=opt,
        future_contact_text=CONSENT_TEXT if opt else None,
        future_contact_consented_at=utcnow() if opt else None,
        contact_consent=True,
        consented_at=utcnow(),
    )
    db.add(v)
    db.flush()
    return v


def contact(db, email):
    c = FutureContact(
        email=email, consent_text=CONSENT_TEXT, consented_at=utcnow(), renewed=True
    )
    db.add(c)
    db.flush()
    return c


def test_registration_verification_dedup_later_withdrawal_and_alternative_source(
    tmp_path,
):
    with build_mail_database(tmp_path)() as db:
        email = "fixture@example.invalid"
        first, second, stale = [
            volunteer(db, email, slug) for slug in ("one", "two", "pending")
        ]
        first_token, second_token, stale_token = [
            issue_email_verification_token(v) for v in (first, second, stale)
        ]
        db.commit()
        assert db.scalar(select(FutureContact)) is None
        verify_email_token(db, first_token)
        verify_email_token(db, second_token)
        c = db.scalars(select(FutureContact)).one()
        assert c.source_volunteer_id == second.id
        assert c.pronouns == "sie/ihr"
        assert not contact_ids_losing_source(db, [second.id])
        assert contact_ids_losing_source(db, [first.id, second.id]) == [c.id]
        reassign_contact_sources(db, [second.id])
        assert c.source_volunteer_id == first.id
        withdraw_address(db, email)
        db.commit()
        verify_email_token(db, stale_token)
        assert db.scalar(select(FutureContact)) is None
        assert not first.future_contact_consent and not second.future_contact_consent


@pytest.fixture
def rate_sessions(tmp_path):
    import os
    from uuid import uuid4

    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.schema import CreateSchema, DropSchema

    from app.database.base import Base
    from app.database.session import create_database_engine

    url = os.getenv("POSTGRES_TEST_URL")
    if not url:
        yield build_mail_database(tmp_path)
        return
    engine = create_database_engine(url)
    schema = f"contact_test_{uuid4().hex}"
    try:
        with engine.begin() as conn:
            conn.execute(CreateSchema(schema))
        isolated = engine.execution_options(schema_translate_map={None: schema})
        Base.metadata.create_all(isolated)
        yield sessionmaker(bind=isolated)
    finally:
        with engine.begin() as conn:
            conn.execute(DropSchema(schema, cascade=True, if_exists=True))
        engine.dispose()


def test_concurrent_reservations_consume_one_rate_slot(rate_sessions):
    sessions = rate_sessions
    with sessions() as db:
        policy = contact_policy(db)
        policy.rate_count, policy.rate_minutes = 1, 10
        ids = [
            queue_contact_mail(
                db,
                contact(db, f"fixture{i}@example.invalid"),
                "future_opportunity",
                {"opportunity_subject": "Hi", "opportunity_text": "Demo"},
            ).id
            for i in range(2)
        ]
        db.commit()
    gate = Barrier(2)

    def reserve(mid):
        with sessions() as db:
            gate.wait(timeout=10)
            try:
                msg = db.get(OutboxMessage, mid)
                _reserve_delivery(
                    db,
                    mid,
                    "smtp",
                    automatic_only=True,
                    contact_key=msg.contact_mail_key,
                    recipient=msg.recipient_email,
                )
                return True
            except MailDeliveryError as exc:
                assert "Versandlimit" in str(exc)
                return False

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(reserve, ids)) == [False, True]


def test_optout_during_smtp_setup_blocks_actual_handoff(tmp_path, monkeypatch):
    from app.models import SMTPConfiguration

    sessions = build_mail_database(tmp_path)
    email = "privacy@example.invalid"

    class WithdrawAtConnection:
        def __init__(self, *args, **kwargs):
            with sessions() as other:
                withdraw_address(other, email)
                # Reuse both SQLite row IDs and the same recipient. A prepared
                # message from the old consent still must never be submitted.
                replacement = queue_contact_mail(
                    other,
                    contact(other, email),
                    "future_opportunity",
                    {"opportunity_subject": "New", "opportunity_text": "Again"},
                )
                assert replacement.id == prepared_id
                other.commit()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def send_message(self, msg):
            pytest.fail("A withdrawn address must never reach the transport")

    monkeypatch.setattr("smtplib.SMTP", WithdrawAtConnection)
    with sessions() as db:
        policy = contact_policy(db)
        policy.rate_count, policy.rate_minutes = 1, 10
        db.add(
            SMTPConfiguration(
                enabled=True,
                host="local.invalid",
                from_email="demo@example.invalid",
                use_ssl=False,
                use_starttls=False,
            )
        )
        msg = queue_contact_mail(
            db,
            contact(db, email),
            "future_opportunity",
            {"opportunity_subject": "Hi", "opportunity_text": "Demo"},
        )
        db.commit()
        prepared_id = msg.id
        with pytest.raises(MailDeliveryError, match="widerrufen"):
            send_outbox_message(db, msg)
        replacement = db.get(OutboxMessage, prepared_id, populate_existing=True)
        assert replacement.subject == "New" and replacement.attempted_at is None


def test_editor_button_and_logo_render_for_separate_contact(tmp_path):
    from app.services.mail_templates import get_mail_template

    with build_mail_database(tmp_path)() as db:
        c = contact(db, "html@example.org")
        t = get_mail_template(db, "future_opportunity")
        t.body_template = (
            "[[logo]]\n{opportunity_text}\n[[button|Widerrufen|{withdrawal_url}]]"
        )
        m = queue_contact_mail(
            db,
            c,
            "future_opportunity",
            {"opportunity_subject": "News", "opportunity_text": "<Team> & <Einsatz>"},
        )
        assert "/branding/logo" in m.html_body and "&lt;Team&gt;" in m.html_body
        url = contact_url(db, c, "widerrufen")
        assert url in m.body and url in m.html_body


def test_slow_setup_rechecks_quota_immediately_before_submission(tmp_path, monkeypatch):
    from app.models import SMTPConfiguration

    sessions = build_mail_database(tmp_path)

    class SlowSetup:
        def __init__(self, *args, **kwargs):
            with sessions() as other:
                initial = other.scalars(select(ContactSubmission)).one()
                initial.reserved_at = utcnow() - timedelta(days=1)
                other.add(ContactSubmission(reserved_at=utcnow()))
                other.commit()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def send_message(self, msg):
            pytest.fail("A slow connection must not bypass the real handoff window")

    monkeypatch.setattr("smtplib.SMTP", SlowSetup)
    with sessions() as db:
        policy = contact_policy(db)
        policy.rate_count, policy.rate_minutes = 1, 10
        db.add(
            SMTPConfiguration(
                enabled=True,
                host="local.invalid",
                from_email="demo@example.org",
                use_ssl=False,
                use_starttls=False,
            )
        )
        msg = queue_contact_mail(
            db,
            contact(db, "fixture@example.org"),
            "future_opportunity",
            {"opportunity_subject": "Hi", "opportunity_text": "Demo"},
        )
        db.commit()
        with pytest.raises(MailDeliveryError, match="Versandlimit"):
            send_outbox_message(db, msg)
        assert not msg.attempted_at and not msg.sent_at


def test_new_opt_in_has_its_own_text_and_clock(tmp_path):
    from dataclasses import replace

    from app.services.registrations import create_registration, update_registration
    from tests.test_registration_service import make_event_and_shifts, registration_data

    with build_mail_database(tmp_path)() as db:
        event, shift, _ = make_event_and_shifts(db)
        data = registration_data()
        registration = create_registration(db, event, data, [shift.id])
        v = registration.volunteer
        original = v.consented_at
        assert v.future_contact_consented_at is None
        token = issue_email_verification_token(v)
        db.commit()
        verify_email_token(db, token)
        update_registration(
            db, v, replace(data, future_contact_consent=True), [shift.id]
        )
        c = db.scalars(select(FutureContact)).one()
        assert c.consent_text == v.future_contact_text == CONSENT_TEXT
        assert v.future_contact_consented_at == c.consented_at
        assert v.consented_at == original
        update_registration(db, v, data, [shift.id])
        assert v.future_contact_consented_at is None and v.future_contact_text is None
        assert v.consented_at == original
        assert not db.scalar(select(FutureContact))
