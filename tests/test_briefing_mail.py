import base64
import smtplib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from email import policy
from email.parser import BytesParser
from threading import Barrier

import pytest
from sqlalchemy import select

from app.models import (
    AssignmentStatus,
    Briefing,
    Event,
    EventStatus,
    OutboxMessage,
    Role,
    SMTPConfiguration,
    Team,
    Volunteer,
)
from app.models.core import BriefingPublication, utcnow
from app.services import mail_delivery
from app.services.admin import AdminWorkflowError, anonymize_volunteer
from app.services.briefing_mail import (
    briefing_page_data,
    process_briefing_outbox,
    publish_briefing,
)
from app.services.mail_templates import BRIEFING_PUBLISHED, get_mail_template
from app.services.registrations import create_registration
from app.services.retention import confirm_deletion, deletion_scope
from tests import test_concurrent_bookings, test_outbox_transports
from tests.test_concurrent_bookings import contact
from tests.test_mail_delivery import FakeSMTP

booking_db = test_concurrent_bookings.booking_db
graph = test_outbox_transports.graph


def setup_audience(sessions, event_id, shift_id, *, count=1):
    from app.models import Shift

    with sessions.begin() as db:
        event = db.get(Event, event_id)
        shift = db.get(Shift, shift_id)
        shift.needed_count = count + 1
        team = Team(event=event, name="Infoteam")
        role = Role(name="Infostand", team=team)
        shift.role = role
        briefing = Briefing(
            event=event, title="Unterlagen", content="Fiktives Briefing"
        )
        db.add_all([team, role, briefing])
        db.flush()
        briefing.team_id = team.id
        db.flush()
        briefing_id = briefing.id
    ids = []
    for i in range(count):
        with sessions() as db:
            result = create_registration(
                db,
                db.get(Event, event_id),
                replace(contact(i), email=f"briefing-{i}@example.org"),
                [shift_id],
            )
            result.volunteer.participation_confirmed_at = utcnow()
            result.volunteer.email_verified_at = utcnow()
            db.commit()
            ids.append(result.volunteer.id)
    return briefing_id, ids


def test_audience_revalidation_and_resume_only_explicit_batch(booking_db, monkeypatch):
    sessions, event_id, (shift_id, other_shift) = booking_db
    briefing_id, ids = setup_audience(sessions, event_id, shift_id, count=7)
    with sessions() as db:
        persons = [db.get(Volunteer, i) for i in ids]
        persons[1].assignments[0].assignment_status = AssignmentStatus.waitlisted
        persons[2].contact_consent = False
        persons[3].email_verified_at = None
        persons[4].participation_confirmed_at = None
        persons[5].assignments[0].shift_id = other_shift
        db.commit()
        key = publish_briefing(db, event_id, briefing_id, "1.0", "test")
        assert key
        queued = list(
            db.scalars(
                select(OutboxMessage).where(
                    OutboxMessage.briefing_publication_key == key
                )
            )
        )
        assert {m.volunteer_id for m in queued} == {ids[0], ids[6]}
        assert all(m.body.count("Fiktives Briefing") == 1 for m in queued)
        persons[6].contact_consent = False
        # A historical/foreign key must never be picked up by the scheduler.
        db.add(
            OutboxMessage(
                volunteer_id=ids[0],
                delivery_mode="automatic",
                kind=BRIEFING_PUBLISHED,
                subject="Alt",
                body="Alt",
                briefing_publication_key="unknown",
            )
        )
        # Configuration can appear after publication (e.g. following a restart).
        relay = SMTPConfiguration(
            enabled=True,
            host="local.invalid",
            port=25,
            use_starttls=False,
            from_email="admin@example.org",
            from_name="Team",
        )
        monkeypatch.setattr(mail_delivery, "get_smtp_configuration", lambda db: relay)
        db.commit()
        monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
        FakeSMTP.sent_messages.clear()
        assert process_briefing_outbox(db) == 1
        assert process_briefing_outbox(db) == 0
        assert len(FakeSMTP.sent_messages) == 1
        counts = briefing_page_data(db, db.get(Event, event_id))["delivery_counts"][key]
        assert counts == {"übergeben": 1, "gestoppt": 1}
        assert FakeSMTP.sent_messages[0]["To"] == persons[0].email
        assert (
            db.get(
                OutboxMessage, next(m.id for m in queued if m.volunteer_id == ids[6])
            ).delivery_mode
            == "disabled"
        )
        assert publish_briefing(db, event_id, briefing_id, "1.0", "test") is None


def test_purging_mail_keeps_deduplication_until_event_is_erased(booking_db):
    sessions, event_id, (shift_id, _) = booking_db
    briefing_id, _ = setup_audience(sessions, event_id, shift_id)
    with sessions() as db:
        key = publish_briefing(db, event_id, briefing_id, "1.0", "test")
        assert key
        message = db.scalars(
            select(OutboxMessage).where(OutboxMessage.briefing_publication_key == key)
        ).one()
        message.sent_at = utcnow() - timedelta(days=8)
        db.commit()
        scope = deletion_scope(db, "message", str(message.id))
        confirm_deletion(db, scope.kind, scope.target, scope.digest, actor="manager")
        db.commit()
        assert publish_briefing(db, event_id, briefing_id, "1.0", "test") is None
        assert process_briefing_outbox(db, publication_key=key) == 0
        db.get(Event, event_id).status = EventStatus.archived
        db.commit()
        scope = deletion_scope(db, "event", str(event_id))
        assert scope.ids["briefing_publications"] == [key]
        confirm_deletion(db, scope.kind, scope.target, scope.digest, actor="manager")
        db.commit()
        assert db.get(BriefingPublication, key) is None
        assert process_briefing_outbox(db, publication_key=key) == 0


def test_disabled_and_empty_drafts_can_later_be_published_manually(booking_db):
    sessions, event_id, (shift_id, _) = booking_db
    briefing_id, ids = setup_audience(sessions, event_id, shift_id)
    with sessions() as db:
        template = get_mail_template(db, BRIEFING_PUBLISHED)
        template.delivery_mode = "disabled"
        db.commit()
        with pytest.raises(AdminWorkflowError, match="deaktiviert"):
            publish_briefing(db, event_id, briefing_id, "1.0", "test")
        db.rollback()
        template.delivery_mode = "manual"
        person = db.get(Volunteer, ids[0])
        person.contact_consent = False
        db.commit()
        with pytest.raises(AdminWorkflowError, match="Empfänger"):
            publish_briefing(db, event_id, briefing_id, "1.0", "test")
        db.rollback()
        assert not db.scalar(
            select(BriefingPublication).where(
                BriefingPublication.briefing_id == briefing_id
            )
        )
        person.contact_consent = True
        db.commit()
        assert publish_briefing(db, event_id, briefing_id, "1.0", "test") is None
        pub = db.scalars(
            select(BriefingPublication).where(
                BriefingPublication.briefing_id == briefing_id
            )
        ).one()
        assert pub.queued_count == 1 and pub.delivery_mode == "manual"
        assert process_briefing_outbox(db) == 0
        template.delivery_mode = "automatic"
        db.commit()


def test_concurrent_publication_and_erasure(booking_db):
    sessions, event_id, (shift_id, _) = booking_db
    briefing_id, ids = setup_audience(sessions, event_id, shift_id, count=2)
    barrier = Barrier(3)

    def publish():
        with sessions() as db:
            barrier.wait(timeout=10)
            return publish_briefing(db, event_id, briefing_id, "1.0", "test")

    def erase():
        with sessions() as db:
            person = db.get(Volunteer, ids[0])
            barrier.wait(timeout=10)
            anonymize_volunteer(db, person)

    with ThreadPoolExecutor(max_workers=3) as pool:
        first = pool.submit(publish)
        second = pool.submit(publish)
        erased = pool.submit(erase)
        assert bool(first.result(timeout=12)) != bool(second.result(timeout=12))
        erased.result(timeout=12)
    with sessions() as db:
        published = db.scalars(
            select(BriefingPublication).where(
                BriefingPublication.briefing_id == briefing_id
            )
        ).one()
        queued = db.scalars(
            select(OutboxMessage).where(
                OutboxMessage.briefing_publication_key == published.key
            )
        ).all()
        assert sum(m.volunteer_id == ids[1] for m in queued) == 1
        for message in queued:
            if message.volunteer_id == ids[0]:
                assert (
                    message.recipient_email is None
                    and not message.body
                    and message.delivery_mode == "disabled"
                )


def test_scheduler_ignores_attempts_and_uses_graph_for_published_snapshot(
    booking_db, graph
):
    sessions, event_id, (shift_id, _) = booking_db
    requests, responses = graph
    briefing_id, _ = setup_audience(sessions, event_id, shift_id, count=3)
    with sessions() as db:
        template = get_mail_template(db, BRIEFING_PUBLISHED)
        original = template.body_template
        original_transport = mail_delivery.outbox_transport(db)
        template.body_template = "[[logo]]\n{briefing_title}: {briefing_text}"
        db.commit()
        key = publish_briefing(db, event_id, briefing_id, "1.0", "test")
        rows = list(
            db.scalars(
                select(OutboxMessage)
                .where(OutboxMessage.briefing_publication_key == key)
                .order_by(OutboxMessage.id)
            )
        )
        rows[0].attempted_at = utcnow()
        rows[1].last_error = "throttled"
        mail_delivery.set_outbox_transport(db, "graph")
        db.commit()
        try:
            responses.append(202)
            assert process_briefing_outbox(db) == 1
            assert process_briefing_outbox(db) == 0
            assert len(requests) == 1
            email = BytesParser(policy=policy.default).parsebytes(
                base64.b64decode(requests[0].content)
            )
            assert email["To"] == rows[2].recipient_email
            assert (
                "Unterlagen: Fiktives Briefing"
                in email.get_body(preferencelist=("plain",)).get_content()
            )
            assert (
                "Unterlagen: Fiktives Briefing"
                in email.get_body(preferencelist=("html",)).get_content()
            )
        finally:
            mail_delivery.set_outbox_transport(db, original_transport)
            template.body_template = original
            db.commit()


def test_visibility_version_and_current_event_are_checked(booking_db):
    sessions, event_id, (shift_id, _) = booking_db
    briefing_id, _ = setup_audience(sessions, event_id, shift_id)
    with sessions() as db:
        briefing = db.get(Briefing, briefing_id)
        briefing.visible_from = utcnow() + timedelta(days=1)
        db.commit()
        with pytest.raises(AdminWorkflowError, match="derzeit"):
            publish_briefing(db, event_id, briefing_id, briefing.version, "test")
        db.rollback()
        with pytest.raises(AdminWorkflowError, match="Version|version"):
            publish_briefing(db, event_id, briefing_id, "andere Version", "test")
        db.rollback()
        with pytest.raises(LookupError):
            publish_briefing(
                db, event_id + 10000, briefing_id, briefing.version, "test"
            )
