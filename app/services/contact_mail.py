"""Queue contact mail and enforce the organization rate limit at delivery."""

import json
from datetime import timedelta
from hashlib import sha256
from secrets import token_hex

from sqlalchemy import delete, func, select

from app.models import FutureContact, OutboxMessage
from app.models.core import utcnow
from app.models.future_contact import ContactDispatch, ContactSubmission
from app.services.future_contacts import (
    as_utc,
    contact_policy,
    contact_url,
    dates,
    valid_contacts_query,
)
from app.services.mail_templates import (
    DISABLED,
    get_mail_template,
    render_mail_body,
    render_template,
)


def queue_contact_mail(db, contact, kind, extra=None, *, expiry=None):
    template = get_mail_template(db, kind)
    if template.delivery_mode == DISABLED:
        return None
    values = {
        "pronouns": contact.pronouns or "",
        "withdrawal_url": contact_url(db, contact, "widerrufen"),
        **(extra or {}),
    }
    subject, body, html = render_contact_copy(db, template, values)
    message = OutboxMessage(
        future_contact_id=contact.id,
        contact_mail_key=token_hex(32),
        contact_reminder_expiry=expiry,
        kind=kind,
        recipient_email=contact.email,
        subject=subject,
        body=body,
        html_body=html,
        delivery_mode=template.delivery_mode,
    )
    db.add(message)
    db.flush()
    return message


def render_contact_copy(db, template, values):
    kind = template.key
    # These links and disclosure always remain available even with custom templates.
    body_template = template.body_template
    if "{withdrawal_url}" not in body_template:
        body_template += "\n\nEinwilligung widerrufen: {withdrawal_url}"
    if kind == "contact_renewal":
        if "{renewal_url}" not in body_template or "{expiry_date}" not in body_template:
            body_template += (
                "\n\nGeplante Löschung: {expiry_date}"
                "\nKontakt verlängern: {renewal_url}"
            )
        from app.services.future_contacts import RENEWAL_TEXT

        if template.body_template != get_default_reminder_body():
            body_template += "\n\nBei Verlängerung gilt: " + RENEWAL_TEXT
    body, html = render_mail_body(db, body_template, values)
    subject = render_template(template.subject_template, values)
    if not subject or len(subject) > 255 or any(char in subject for char in "\r\n"):
        raise ValueError(
            "Der Betreff muss einzeilig sein und darf höchstens 255 Zeichen enthalten."
        )
    return subject, body, html


def get_default_reminder_body():
    from app.services.mail_templates import DEFAULT_TEMPLATES

    return next(t.body for t in DEFAULT_TEMPLATES if t.key == "contact_renewal")


def eligible_selected(db, policy, selected):
    if not selected:
        raise ValueError("Bitte mindestens einen Kontakt auswählen.")
    ids = sorted(set(selected))
    if ids[0] <= 0 or ids[-1] > 2**63 - 1:
        raise ValueError("Die Empfängerauswahl ist ungültig.")
    query = valid_contacts_query(policy, utcnow()).order_by(FutureContact.id)
    rows = []
    # Keep integer parameters below the SQLite and PostgreSQL bind limits.
    for offset in range(0, len(ids), 500):
        rows.extend(
            db.scalars(query.where(FutureContact.id.in_(ids[offset : offset + 500])))
        )
    if len(rows) != len(ids):
        raise ValueError(
            "Der Empfängerkreis hat sich geändert. Bitte die Vorschau erneut öffnen."
        )
    return rows


def preview_signature(subject, text, rows, template):
    data = [
        subject,
        text,
        template.subject_template,
        template.body_template,
        template.delivery_mode,
        [(c.id, c.email, as_utc(c.consented_at).isoformat()) for c in rows],
    ]
    return sha256(json.dumps(data, ensure_ascii=False).encode()).hexdigest()


def queue_campaign(db, signature, nonce, subject, text, selected):
    policy = contact_policy(db, lock=True)
    if not policy.rate_count or not policy.rate_minutes:
        raise ValueError("Bitte zuerst ein Versandlimit im Adminmenü festlegen.")
    if db.get(ContactDispatch, nonce):
        return []
    template = get_mail_template(db, "future_opportunity")
    rows = eligible_selected(db, policy, selected)
    if preview_signature(subject, text, rows, template) != signature:
        raise ValueError("Die Vorschau ist nicht mehr aktuell.")
    if template.delivery_mode == DISABLED:
        raise ValueError("Die Vorlage für Aussendungen ist deaktiviert.")
    db.add(ContactDispatch(nonce=nonce))
    ids = [
        queue_contact_mail(
            db,
            c,
            "future_opportunity",
            {
                "opportunity_subject": subject,
                "opportunity_text": text,
            },
        ).id
        for c in rows
    ]
    db.commit()
    return ids


def check_current_consent(db, message, policy):
    now = utcnow()
    contact = db.get(FutureContact, message.future_contact_id, populate_existing=True)
    if (
        not contact
        or contact.email != message.recipient_email
        or message.delivery_mode == DISABLED
    ):
        raise ValueError("Für diese Adresse fehlt eine gültige Einwilligung.")
    reminder, expires = dates(contact, policy)
    if expires and expires <= now:
        raise ValueError("Die Einwilligung ist abgelaufen.")
    if message.kind == "contact_renewal":
        if (
            not reminder
            or reminder > now
            or not contact.reminded_at
            or not message.contact_reminder_expiry
            or as_utc(message.contact_reminder_expiry) != expires
        ):
            raise ValueError("Die Erinnerungsmail ist nicht fällig.")
        return
    if message.kind != "future_opportunity":
        raise ValueError("Unbekannter Zweck der Kontaktnachricht.")


def update_rate_slot(db, policy, now, slot_id=None, *, valid_until=None):
    if not policy.rate_count or not policy.rate_minutes:
        raise ValueError("Das Versandlimit für Aussendungen ist nicht eingerichtet.")
    since = now - timedelta(minutes=policy.rate_minutes)
    query = select(func.count(ContactSubmission.id)).where(
        ContactSubmission.reserved_at > since
    )
    if slot_id is not None:
        query = query.where(ContactSubmission.id != slot_id)
    if db.scalar(query) >= policy.rate_count:
        raise ValueError("Versandlimit erreicht. Die Nachricht bleibt in der Outbox.")
    if slot_id is None:
        reservation = ContactSubmission(reserved_at=now)
        db.add(reservation)
        db.flush()
        return reservation.id
    reservation = db.get(ContactSubmission, slot_id, populate_existing=True)
    if reservation is None:
        raise ValueError("Die Versandreservierung ist abgelaufen.")
    reservation.reserved_at = valid_until or now
    return slot_id


def reserve_contact_submission(db, message):
    """Called in the same transaction as the OutboxMessage reservation."""
    policy = contact_policy(db, lock=True)
    check_current_consent(db, message, policy)
    if message.kind == "contact_renewal":
        return None
    return update_rate_slot(db, policy, utcnow())


def prune_dispatch_records(db, now):
    # The longest configurable window is a week. Preserve live reservations
    # when an operator increases the window.
    db.execute(
        delete(ContactSubmission).where(
            ContactSubmission.reserved_at <= now - timedelta(days=7)
        )
    )
    db.execute(
        delete(ContactDispatch).where(
            ContactDispatch.created_at < now - timedelta(days=2)
        )
    )
