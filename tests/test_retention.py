"""Transactional cleanup in a disposable SQLite database or PostgreSQL CI."""

import json
import os
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database.base import Base
from app.database.session import create_database_engine
from app.models import AuditLog, Event, EventStatus, OutboxMessage, Volunteer
from app.models.core import RetentionPolicy, utcnow
from app.services.retention import RetentionError, confirm_deletion, deletion_scope
from app.services.retention_schedule import run_rule
from app.services.volunteers import deterministic_email_hash


@pytest.fixture
def db(tmp_path):
    url = os.environ.get("POSTGRES_TEST_URL")
    engine = create_database_engine(url or f"sqlite:///{tmp_path / 'cleanup.sqlite'}")
    if not url:
        Base.metadata.create_all(engine)
    with Session(engine) as session:
        try:
            yield session
        finally:
            session.rollback()
    engine.dispose()


def add_event(db, *, archived=False):
    event = Event(
        slug=uuid4().hex,
        name="Testveranstaltung",
        status=EventStatus.archived if archived else EventStatus.active,
        archived_at=utcnow() if archived else None,
    )
    db.add(event)
    db.flush()
    return event


def add_registration(db, event, email):
    volunteer = Volunteer(
        event_id=event.id,
        email=email,
        email_normalized=email,
        email_hash=deterministic_email_hash(email),
        first_name="Test",
        last_name="Person",
    )
    db.add(volunteer)
    db.flush()
    return volunteer


def add_mail(db, person, *, sent_at=None, attempted_at=None, error=None):
    item = OutboxMessage(
        volunteer_id=person.id,
        kind="test",
        subject="Fiktive Nachricht",
        body="Nur Test",
        sent_at=sent_at,
        attempted_at=attempted_at,
        last_error=error,
    )
    db.add(item)
    db.flush()
    return item


def erase(db, scope):
    confirm_deletion(db, scope.kind, scope.target, scope.digest, actor="manager")
    db.expire_all()


def test_single_registration_deletion_preserves_other_event(db):
    first, second = add_event(db), add_event(db)
    email = f"same-{uuid4().hex}@example.invalid"
    a, b = [add_registration(db, e, email) for e in (first, second)]
    unrelated = add_registration(db, first, "other@example.invalid")
    ma, mb = add_mail(db, a), add_mail(db, b)
    a_id, b_id, u_id, ma_id, mb_id = a.id, b.id, unrelated.id, ma.id, mb.id
    scope = deletion_scope(db, "registration", str(a_id))
    assert scope.counts == {"volunteers": 1, "outbox_messages": 1}
    erase(db, scope)
    assert db.get(Volunteer, a_id) is None
    assert db.get(Volunteer, b_id) is not None
    assert db.get(Volunteer, u_id) is not None
    assert db.get(OutboxMessage, ma_id) is None
    assert db.get(OutboxMessage, mb_id) is not None
    receipt = db.scalar(
        select(AuditLog)
        .where(AuditLog.action == "privacy.deleted")
        .order_by(AuditLog.id.desc())
    )
    assert receipt.actor_user_id == "manager"
    assert email not in receipt.metadata_json
    assert "Nur Test" not in receipt.metadata_json


def test_person_deletion_rechecks_changed_scope_and_unresolved_handoff(db):
    email = f"person-{uuid4().hex}@example.invalid"
    a = add_registration(db, add_event(db), email)
    scope = deletion_scope(db, "person", email.upper())
    b = add_registration(db, add_event(db), email)
    with pytest.raises(RetentionError, match="geändert"):
        erase(db, scope)
    mail = add_mail(db, b, attempted_at=utcnow())
    scope = deletion_scope(db, "person", email)
    assert scope.counts["volunteers"] == 2 and scope.blockers
    with pytest.raises(RetentionError, match="offenen Punkte"):
        erase(db, scope)
    mail.sent_at = utcnow()
    db.flush()
    a_id, b_id = a.id, b.id
    erase(db, deletion_scope(db, "person", email))
    assert db.get(Volunteer, a_id) is None and db.get(Volunteer, b_id) is None


def test_archived_event_and_sent_mail_cutoffs(db):
    now = utcnow()
    active, archived, legacy = (
        add_event(db),
        add_event(db, archived=True),
        add_event(db, archived=True),
    )
    active.archived_at = archived.archived_at = now - timedelta(days=30)
    legacy.archived_at = None
    eid = archived.id
    active_id, legacy_id = active.id, legacy.id
    a = add_registration(db, active, f"only-{uuid4().hex}@example.invalid")
    db.add_all(
        [
            RetentionPolicy(kind="outbox", days=7, mode="automatic"),
            RetentionPolicy(kind="events", days=30, mode="automatic"),
        ]
    )
    at = now - timedelta(days=7)
    due = add_mail(db, a, sent_at=at)
    early = add_mail(db, a, sent_at=at + timedelta(microseconds=1))
    pending = add_mail(db, a)
    failed = add_mail(db, a, error="invalid_recipient")
    unclear = add_mail(db, a, attempted_at=at)
    db.flush()
    due_id = due.id
    keep = [x.id for x in (early, pending, failed, unclear)]
    assert (
        due_id
        not in deletion_scope(
            db, "rule", "outbox", now=now - timedelta(microseconds=1)
        ).ids["outbox_messages"]
    )
    run_rule(db, "outbox", now)
    run_rule(db, "events", now)
    db.expire_all()
    assert db.get(Event, eid) is None
    assert db.get(Event, active_id) is not None and db.get(Event, legacy_id) is not None
    assert db.get(OutboxMessage, due_id) is None
    assert all(db.get(OutboxMessage, i) for i in keep)
    with pytest.raises(RetentionError, match="archivierte"):
        deletion_scope(db, "event", str(active_id))


def test_confirmation_links_only_preview_and_schedule_deduplicates(db):
    now = utcnow()
    person = add_registration(db, add_event(db), "review@example.invalid")
    item = add_mail(db, person, sent_at=now - timedelta(days=8))
    policy = RetentionPolicy(
        kind="outbox", days=7, mode="confirm", recipient="board@example.invalid"
    )
    db.add(policy)
    db.flush()
    requested = run_rule(db, "outbox", now)
    assert requested is not None
    mail = db.get(OutboxMessage, requested)
    assert mail.kind == "privacy_approval" and mail.volunteer_id is None
    assert mail.recipient_email == "board@example.invalid"
    assert "/admin/datenschutz/regeln/outbox" in mail.body
    assert person.email not in mail.body
    assert run_rule(db, "outbox", now) is None
    assert db.get(OutboxMessage, item.id) is item
    policy.mode = "off"
    db.flush()
    assert run_rule(db, "outbox", now) is None
    assert db.get(OutboxMessage, item.id) is item


def test_unknown_provider_result_can_only_be_removed_after_review(db):
    person = add_registration(db, add_event(db), "unknown@example.invalid")
    item = add_mail(db, person, attempted_at=utcnow(), error="submission_unknown")
    ident = item.id
    scope = deletion_scope(db, "message", str(ident))
    assert scope.review_delivery
    with pytest.raises(RetentionError, match="Zustellergebnis"):
        erase(db, scope)
    confirm_deletion(
        db, "message", str(ident), scope.digest, actor="manager", delivery_reviewed=True
    )
    db.expire_all()
    assert db.get(OutboxMessage, ident) is None


def test_external_file_references_require_confirmation_of_actual_removal(db):
    from app.models import FileRecord, FileType

    event = add_event(db, archived=True)
    volunteer = add_registration(db, event, "external@example.invalid")
    item = FileRecord(
        volunteer_id=volunteer.id,
        storage_path="external/test.pdf",
        file_type=FileType.document,
    )
    db.add(item)
    db.flush()
    eid, fid = event.id, item.id
    scope = deletion_scope(db, "event", str(eid))
    assert scope.review_files and scope.counts["file_records"] == 1
    with pytest.raises(RetentionError, match="extern"):
        erase(db, scope)
    confirm_deletion(
        db,
        "event",
        str(eid),
        scope.digest,
        actor="manager",
        external_files_removed=True,
    )
    db.expire_all()
    assert db.get(Event, eid) is None
    assert db.get(FileRecord, fid) is None


def test_event_erasure_includes_signed_documents_and_only_dependent_contacts(db):
    from app.models import FutureContact
    from app.services.future_contacts import (
        CONSENT_TEXT,
        RENEWAL_TEXT,
        check_link,
        grant_from_registration,
        renew,
        token_for,
    )
    from app.services.privacy_export import find_candidates, render_copy

    gone = add_event(db, archived=True)
    kept = add_event(db)
    email = f"shared-{uuid4().hex}@example.invalid"
    moved = add_registration(db, kept, email)
    # The archived registration supplies the newer proof before removal.
    first = add_registration(db, gone, email)
    dependent = add_registration(db, gone, f"source-{uuid4().hex}@example.invalid")
    independent = add_registration(db, gone, f"renewed-{uuid4().hex}@example.invalid")
    independent.pronouns = "dey"
    now = utcnow()
    for i, record in enumerate((moved, first, dependent, independent)):
        record.future_contact_text = CONSENT_TEXT
        record.future_contact_consented_at = now - timedelta(minutes=4 - i)
        record.future_contact_consent = True
        record.email_verified_at = now
        grant_from_registration(db, record)
    first.guardian_document = b"fictitious signed PDF"
    first.guardian_document_digest = "a" * 64
    moved.guardian_document = b"document for another event"
    moved.guardian_document_digest = "b" * 64
    db.flush()
    shared_contact = db.scalar(
        select(FutureContact).where(FutureContact.email == email)
    )
    renewed = db.scalar(
        select(FutureContact).where(FutureContact.email == independent.email)
    )
    lost = db.scalar(
        select(FutureContact).where(FutureContact.email == dependent.email)
    )
    renew(db, renewed)
    renewed_address = renewed.email
    withdraw_token = token_for(renewed, "widerrufen")
    mail = OutboxMessage(
        future_contact_id=lost.id,
        kind="future_opportunity",
        recipient_email=dependent.email,
        subject="Fiktiver Hinweis",
        body="Beispiel",
        delivery_mode="manual",
    )
    db.add(mail)
    db.flush()
    mail_id, retained_id = mail.id, moved.id
    shared_id, renewed_id, lost_id = shared_contact.id, renewed.id, lost.id
    scope = deletion_scope(db, "event", str(gone.id))
    assert scope.counts["guardian_consents"] == 1
    assert scope.counts["future_contacts"] == 1
    assert scope.ids["outbox_messages"] == [mail_id]
    first.guardian_document_digest = "c" * 64
    db.flush()
    with pytest.raises(RetentionError, match="geändert"):
        erase(db, scope)
    erase(db, deletion_scope(db, "event", str(gone.id)))
    assert (
        db.get(Volunteer, retained_id).guardian_document
        == b"document for another event"
    )
    assert db.get(FutureContact, lost_id) is None
    assert db.get(OutboxMessage, mail_id) is None
    assert db.get(FutureContact, shared_id).source_volunteer_id == retained_id
    assert db.get(FutureContact, renewed_id).renewed

    candidates = find_candidates(db, renewed_address)
    assert list(candidates) == [f"kontakt-{renewed_id}"]
    report = render_copy(db, candidates, list(candidates))
    assert renewed_address in report and RENEWAL_TEXT in report and "dey" in report
    assert "Aktiv verlängert: Ja" in report
    assert withdraw_token not in report and "Fiktiver Hinweis" not in report
    assert check_link(db, renewed_id, "widerrufen", withdraw_token) is not None

    erase(db, deletion_scope(db, "person", renewed_address))
    assert find_candidates(db, renewed_address) == {}
    assert check_link(db, renewed_id, "widerrufen", withdraw_token) is None
    receipt = db.scalar(
        select(AuditLog)
        .where(AuditLog.action == "privacy.deleted")
        .order_by(AuditLog.id.desc())
    )
    assert receipt.actor_user_id == "manager" and receipt.created_at is not None
    assert json.loads(receipt.metadata_json) == {
        "rule": "person",
        "counts": {"future_contacts": 1},
    }
    assert receipt.entity_id is None and renewed_address not in receipt.metadata_json


def test_full_person_erasure_after_last_event_includes_pending_contact_mail(db):
    from app.models import FutureContact

    email = f"standalone-{uuid4().hex}@example.invalid"
    contact = FutureContact(
        email=email, consented_at=utcnow(), consent_text="Test", renewed=True
    )
    db.add(contact)
    db.flush()
    message = OutboxMessage(
        future_contact_id=contact.id,
        kind="future_opportunity",
        subject="Test",
        body="Beispiel",
        delivery_mode="automatic",
        attempted_at=utcnow(),
    )
    db.add(message)
    db.flush()
    scope = deletion_scope(db, "person", email)
    assert scope.counts == {"future_contacts": 1, "outbox_messages": 1}
    with pytest.raises(RetentionError, match="offenen Punkte"):
        erase(db, scope)
    message.sent_at = utcnow()
    db.flush()
    contact_id, msg_id = contact.id, message.id
    erase(db, deletion_scope(db, "person", email))
    assert db.get(FutureContact, contact_id) is None
    assert db.get(OutboxMessage, msg_id) is None


def test_periodic_entrypoint_runs_contacts_without_draining_transactional_mail(
    tmp_path, monkeypatch
):
    from sqlalchemy.orm import sessionmaker

    from app.models import FutureContact
    from app.models.future_contact import ContactPolicy
    from app.services import contact_schedule, retention_schedule

    engine = create_database_engine(f"sqlite:///{tmp_path/'periodic.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(retention_schedule, "get_session_factory", lambda: factory)
    monkeypatch.setattr(contact_schedule, "transport_available", lambda *_: False)
    with factory.begin() as db:
        event = add_event(db)
        volunteer = add_registration(db, event, "example@example.invalid")
        old_mail = add_mail(db, volunteer).id
        db.add(ContactPolicy(id=1, mode="automatic", duration_days=10, reminder_days=3))
        db.add(
            FutureContact(
                email="remind@example.invalid",
                consented_at=utcnow() - timedelta(days=8),
                consent_text="Test",
                renewed=True,
            )
        )
    assert retention_schedule.main() == 0
    assert retention_schedule.main() == 0
    with factory() as db:
        assert db.get(OutboxMessage, old_mail).attempted_at is None
        reminders = db.scalars(
            select(OutboxMessage).where(OutboxMessage.kind == "contact_renewal")
        ).all()
        assert len(reminders) == 1
        assert reminders[0].recipient_email == "remind@example.invalid"
    engine.dispose()


def test_held_event_does_not_block_independent_automatic_event_erasure(db, monkeypatch):
    monkeypatch.setattr("app.services.retention_schedule.BATCH_SIZE", 1)
    now = utcnow()
    held, ready = add_event(db, archived=True), add_event(db, archived=True)
    held.archived_at = ready.archived_at = now - timedelta(days=9)
    person = add_registration(db, held, "blocked@example.invalid")
    add_mail(db, person, attempted_at=now)
    db.add(RetentionPolicy(kind="events", days=8, mode="automatic"))
    db.flush()
    held_id, ready_id = held.id, ready.id
    run_rule(db, "events", now)
    db.expire_all()
    assert db.get(Event, held_id) is not None
    assert db.get(Event, ready_id) is None
