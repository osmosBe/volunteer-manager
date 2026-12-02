"""Plan reminders and expire opt-ins only after an operator activated a rule."""

import hashlib
import json
from datetime import timedelta

from sqlalchemy import func, select

from app.models import FutureContact, OutboxMessage
from app.models.core import utcnow
from app.models.future_contact import ContactSubmission
from app.services.contact_mail import prune_dispatch_records, queue_contact_mail
from app.services.email_addresses import validate_email_address
from app.services.future_contacts import (
    as_utc,
    contact_policy,
    contact_url,
    dates,
    remove_contact,
)
from app.services.mail_delivery import (
    BATCH_LIMIT,
    deliver_automatic_ids,
    outbox_transport,
    transport_available,
)


def proposed_rule(mode, duration, lead, email):
    if mode not in {"disabled", "automatic", "confirm"}:
        raise ValueError("Unbekannter Ausführungsmodus.")
    if mode != "disabled" and (
        not duration or not lead or not 1 <= lead < duration <= 36500
    ):
        raise ValueError(
            "Der Vorlauf muss mindestens einen Tag betragen und kürzer als die "
            "Aufbewahrungsfrist sein."
        )
    email = validate_email_address(email) if mode == "confirm" else None
    return mode, duration, lead, email


def configure(db, mode, duration, lead, email):
    policy = contact_policy(db, lock=True)
    mode, duration, lead, email = proposed_rule(mode, duration, lead, email)
    changed = (mode, duration, lead, email) != (
        policy.mode,
        policy.duration_days,
        policy.reminder_days,
        policy.approval_email,
    )
    if duration != policy.duration_days:
        # Previously queued reminders may contain obsolete dates. Disable them;
        # new reminders are generated only on a future scheduled run.
        from sqlalchemy import update

        db.execute(
            update(OutboxMessage)
            .where(
                OutboxMessage.kind == "contact_renewal",
                OutboxMessage.sent_at.is_(None),
                OutboxMessage.attempted_at.is_(None),
            )
            .values(delivery_mode="disabled")
        )
        db.execute(update(FutureContact).values(reminded_at=None))
    if changed:
        policy.approval_scope = None
    policy.mode, policy.duration_days, policy.reminder_days, policy.approval_email = (
        mode,
        duration,
        lead,
        email,
    )
    db.commit()


def due_contacts(db, policy, now, *, blocked=False):
    if policy.mode == "disabled":
        return []
    unresolved = (
        select(OutboxMessage.id)
        .where(
            OutboxMessage.future_contact_id == FutureContact.id,
            OutboxMessage.attempted_at.is_not(None),
            OutboxMessage.sent_at.is_(None),
        )
        .exists()
    )
    return list(
        db.scalars(
            select(FutureContact)
            .where(
                FutureContact.consented_at
                <= now - timedelta(days=policy.duration_days),
                unresolved if blocked else ~unresolved,
            )
            .order_by(FutureContact.id)
        )
    )


def scope(policy, contacts):
    fields = [
        policy.mode,
        policy.duration_days,
        policy.reminder_days,
        policy.approval_email,
        [(c.id, as_utc(c.consented_at).isoformat()) for c in contacts],
    ]
    return hashlib.sha256(json.dumps(fields).encode()).hexdigest()


def erase_due(db, policy, contacts, actor):
    for c in contacts:
        remove_contact(db, c)
    policy.approval_scope = None
    if contacts:
        from app.services.retention import record_deletion

        record_deletion(
            db,
            rule="future_contacts",
            counts={"future_contacts": len(contacts)},
            actor=actor,
        )


def confirm_erasure(db, expected_scope, actor):
    policy = contact_policy(db, lock=True)
    due = due_contacts(db, policy, utcnow())
    if not due or policy.mode != "confirm" or expected_scope != scope(policy, due):
        raise ValueError("Löschumfang geändert. Bitte die Vorschau erneut prüfen.")
    erase_due(db, policy, due, actor)
    db.commit()


def process_contact_schedule(db):
    now = utcnow()
    policy = contact_policy(db, lock=True)
    approval_id = None
    prune_dispatch_records(db, now)
    if policy.mode != "disabled":
        earliest = now - timedelta(days=policy.duration_days)
        latest = earliest + timedelta(days=policy.reminder_days)
        targets = db.scalars(
            select(FutureContact)
            .where(
                FutureContact.consented_at > earliest,
                FutureContact.consented_at <= latest,
                FutureContact.reminded_at.is_(None),
            )
            .order_by(FutureContact.id)
            .execution_options(yield_per=BATCH_LIMIT)
        )
        for contact in targets:
            _, expires = dates(contact, policy)
            msg = queue_contact_mail(
                db,
                contact,
                "contact_renewal",
                {
                    "expiry_date": expires.strftime("%d.%m.%Y"),
                    "renewal_url": contact_url(db, contact, "verlaengern"),
                },
                expiry=expires,
            )
            if msg:
                contact.reminded_at = now
        due = due_contacts(db, policy, now)
        if due and policy.mode == "automatic":
            erase_due(db, policy, due, "automatic")
        elif (
            due
            and policy.mode == "confirm"
            and scope(policy, due) != policy.approval_scope
        ):
            from app.services.retention_notifications import queue_approval

            approval_id = queue_approval(
                db, policy.approval_email, "/admin/datenschutz/wiederkontakt"
            ).id
            policy.approval_scope = scope(policy, due)
    db.commit()
    # Restrict to explicitly generated contact mail. Never drain the existing
    # transactional outbox when enabling the scheduled contact job.
    transport = outbox_transport(db)
    if not transport_available(db, transport):
        return
    if approval_id:
        deliver_automatic_ids(db, [approval_id], transport)
    if policy.mode != "disabled":
        earliest = now - timedelta(days=policy.duration_days)
        latest = earliest + timedelta(days=policy.reminder_days)
        pending = _pending_contacts("contact_renewal").where(
            FutureContact.consented_at > earliest,
            FutureContact.consented_at <= latest,
            FutureContact.reminded_at.is_not(None),
        )
        _deliver_pages(db, pending, transport)
    if policy.rate_count and policy.rate_minutes:
        window_start = utcnow() - timedelta(minutes=policy.rate_minutes)
        used = db.scalar(
            select(func.count(ContactSubmission.id)).where(
                ContactSubmission.reserved_at > window_start
            )
        )
        if used < policy.rate_count:
            _deliver_pages(
                db,
                _pending_contacts("future_opportunity"),
                transport,
                available=policy.rate_count - used,
            )


def _pending_contacts(kind):
    return (
        select(OutboxMessage.id)
        .join(FutureContact, FutureContact.id == OutboxMessage.future_contact_id)
        .where(
            OutboxMessage.kind == kind,
            OutboxMessage.delivery_mode == "automatic",
            OutboxMessage.sent_at.is_(None),
            OutboxMessage.attempted_at.is_(None),
            OutboxMessage.last_error.is_(None),
        )
    )


def _deliver_pages(db, statement, transport, *, available=None):
    # Restrict work to the snapshot for this run, even if new mail arrives.
    # Advancing by ID lets a later page proceed even when a provider rejects
    # a message or the corresponding contact withdraws during this run.
    through = db.scalar(statement.order_by(OutboxMessage.id.desc()).limit(1))
    after = 0
    while (
        through is not None and after < through and (available is None or available > 0)
    ):
        size = min(BATCH_LIMIT, available) if available is not None else BATCH_LIMIT
        ids = list(
            db.scalars(
                statement.where(OutboxMessage.id > after, OutboxMessage.id <= through)
                .order_by(OutboxMessage.id)
                .limit(size)
            )
        )
        if not ids:
            break
        sent = deliver_automatic_ids(db, ids, transport)
        after = ids[-1]
        if available is not None:
            available -= sent
