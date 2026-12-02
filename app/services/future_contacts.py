"""One independently revocable consent per verified address and organization."""

import hashlib
import hmac
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.database.session import reserve_sqlite_writer
from app.models import FutureContact, OutboxMessage, Volunteer
from app.models.core import utcnow
from app.models.future_contact import ContactPolicy
from app.services.mail_links import mail_link_base_url

CONSENT_TEXT = (
    "Die veranstaltende Organisation darf mich künftig über weitere "
    "Ehrenamtsmöglichkeiten informieren."
)
RENEWAL_TEXT = (
    "Ich möchte weiterhin über weitere Ehrenamtsmöglichkeiten dieser Organisation "
    "informiert werden. Dafür werden meine E-Mail-Adresse, meine freiwillige "
    "Anrede bzw. Pronomen und der Nachweis dieser Einwilligung gespeichert."
)


def as_utc(value: datetime) -> datetime:
    return (
        value.replace(tzinfo=timezone.utc)
        if value.tzinfo is None
        else value.astimezone(timezone.utc)
    )


def contact_policy(db: Session, *, lock: bool = False) -> ContactPolicy:
    if lock:
        reserve_sqlite_writer(db)
    query = select(ContactPolicy).where(ContactPolicy.id == 1)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    policy = db.scalar(query)
    if policy is None:
        insert = sqlite_insert if db.get_bind().dialect.name == "sqlite" else pg_insert
        db.execute(
            insert(ContactPolicy)
            .values(id=1, mode="disabled")
            .on_conflict_do_nothing(index_elements=["id"])
        )
        policy = db.scalars(query).one()
    return policy


def dates(contact: FutureContact, policy: ContactPolicy):
    if (
        policy.mode == "disabled"
        or policy.duration_days is None
        or policy.reminder_days is None
    ):
        return None, None
    expires = as_utc(contact.consented_at) + timedelta(days=policy.duration_days)
    return expires - timedelta(days=policy.reminder_days), expires


def valid_contacts_query(policy: ContactPolicy, now: datetime):
    query = select(FutureContact)
    if policy.mode != "disabled" and policy.duration_days is not None:
        query = query.where(
            FutureContact.consented_at > now - timedelta(days=policy.duration_days)
        )
    return query


def grant_from_registration(db: Session, volunteer: Volunteer) -> None:
    if (
        not volunteer.future_contact_consent
        or not volunteer.email_verified_at
        or volunteer.anonymized_at
    ):
        return
    contact_policy(db, lock=True)
    contact = db.scalar(
        select(FutureContact).where(FutureContact.email == volunteer.email_normalized)
    )
    if not volunteer.future_contact_text or not volunteer.future_contact_consented_at:
        return
    if contact is not None and as_utc(contact.consented_at) >= as_utc(
        volunteer.future_contact_consented_at
    ):
        return
    if contact is None:
        contact = FutureContact(email=volunteer.email_normalized)
        db.add(contact)
    if not contact.renewed:
        contact.source_volunteer_id = volunteer.id
    contact.pronouns = volunteer.pronouns
    contact.consented_at = volunteer.future_contact_consented_at
    contact.consent_text = volunteer.future_contact_text
    contact.reminded_at = None
    db.flush()


def remove_contact(db: Session, contact: FutureContact) -> None:
    db.execute(
        update(Volunteer)
        .where(Volunteer.email_normalized == contact.email)
        .values(
            future_contact_consent=False,
            future_contact_text=None,
            future_contact_consented_at=None,
        )
    )
    db.delete(contact)
    db.flush()


def withdraw_address(db: Session, email: str) -> None:
    contact_policy(db, lock=True)
    contact = db.scalar(select(FutureContact).where(FutureContact.email == email))
    if contact is not None:
        remove_contact(db, contact)
    else:
        db.execute(
            update(Volunteer)
            .where(Volunteer.email_normalized == email)
            .values(
                future_contact_consent=False,
                future_contact_text=None,
                future_contact_consented_at=None,
            )
        )


def contact_source_changes(db, volunteer_ids):
    contacts = db.scalars(
        select(FutureContact)
        .where(FutureContact.source_volunteer_id.in_(volunteer_ids))
        .order_by(FutureContact.id)
    )
    for contact in contacts:
        alternative = db.scalar(
            select(Volunteer.id)
            .where(
                Volunteer.id.not_in(volunteer_ids),
                Volunteer.email_normalized == contact.email,
                Volunteer.future_contact_consent.is_(True),
                Volunteer.future_contact_text.is_not(None),
                Volunteer.future_contact_consented_at.is_not(None),
                Volunteer.email_verified_at.is_not(None),
                Volunteer.anonymized_at.is_(None),
            )
            .order_by(Volunteer.future_contact_consented_at.desc(), Volunteer.id)
            .limit(1)
        )
        yield contact, alternative


def contact_ids_losing_source(db, volunteer_ids) -> list[int]:
    return [
        c.id
        for c, alternative in contact_source_changes(db, volunteer_ids)
        if alternative is None
    ]


def reassign_contact_sources(db, volunteer_ids) -> None:
    for contact, alternative in contact_source_changes(db, volunteer_ids):
        if alternative is not None:
            source = db.get(Volunteer, alternative)
            contact.source_volunteer_id = source.id
            contact.consented_at = source.future_contact_consented_at
            contact.consent_text = source.future_contact_text
            contact.pronouns = source.pronouns
            contact.reminded_at = None
    db.flush()


def token_for(contact: FutureContact, action: str) -> str:
    payload = f"{contact.id}/{action}"
    if action == "verlaengern":
        payload += f"/{as_utc(contact.consented_at).isoformat()}"
    return hmac.new(
        bytes.fromhex(contact.link_key), payload.encode("utf-8"), hashlib.sha256
    ).hexdigest()


def contact_url(db, contact, action):
    base = mail_link_base_url(db)
    path = f"/anmeldung/wiederkontakt/{contact.id}/{action}"
    return f"{base}{path}/{token_for(contact, action)}"


def check_link(db, contact_id, action, token, *, lock=False):
    if action not in {"verlaengern", "widerrufen"}:
        return None
    policy = contact_policy(db, lock=lock)
    contact = db.get(FutureContact, contact_id, populate_existing=True)
    if not contact or not hmac.compare_digest(
        token_for(contact, action).encode("ascii"), token.encode("utf-8")
    ):
        return None
    if action == "verlaengern":
        _, expires = dates(contact, policy)
        if not expires or expires <= utcnow():
            return None
    return contact


def renew(db: Session, contact: FutureContact):
    contact.consented_at = utcnow()
    contact.consent_text = RENEWAL_TEXT
    contact.renewed = True
    contact.source_volunteer_id = None
    contact.reminded_at = None
    db.execute(
        delete(OutboxMessage).where(
            OutboxMessage.future_contact_id == contact.id,
            OutboxMessage.kind == "contact_renewal",
            OutboxMessage.sent_at.is_(None),
            OutboxMessage.attempted_at.is_(None),
        )
    )
