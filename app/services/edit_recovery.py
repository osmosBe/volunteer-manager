"""Issue a short-lived, single-use replacement through the registration mailbox."""

from datetime import timedelta
from secrets import token_urlsafe

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database.session import lock_for_update, reserve_sqlite_writer
from app.models import Event, OutboxMessage, Volunteer
from app.models.core import utcnow
from app.services.email_addresses import EmailAddressError, validate_email_address
from app.services.mail_links import mail_link_base_url
from app.services.mail_templates import queue_templated_mail
from app.services.registrations import _as_utc, hash_edit_token

RECOVERY_LIFETIME = timedelta(minutes=30)


def _eligible(volunteer: Volunteer) -> bool:
    return bool(
        volunteer.edit_token_hash
        and volunteer.edit_token_revoked_at is None
        and volunteer.anonymized_at is None
    )


def request_edit_link(db: Session, event: Event, address: str) -> OutboxMessage | None:
    try:
        email = validate_email_address(address)
    except EmailAddressError:
        return None
    reserve_sqlite_writer(db)
    matches = list(
        db.scalars(
            select(Volunteer)
            .where(Volunteer.event_id == event.id, Volunteer.email_normalized == email)
            .order_by(Volunteer.id)
            .limit(2)
        )
    )
    if len(matches) != 1:
        return None
    volunteer = matches[0]
    lock_for_update(db, volunteer)
    if volunteer.email_normalized != email or not _eligible(volunteer):
        return None
    now = utcnow()
    if (
        volunteer.edit_recovery_requested_at
        and now - _as_utc(volunteer.edit_recovery_requested_at) < RECOVERY_LIFETIME
    ):
        return None
    token = token_urlsafe(32)
    message = queue_templated_mail(
        db,
        volunteer,
        "edit_link_recovery",
        {"edit_url": f"{mail_link_base_url(db)}/anmeldung/verwaltungslink/{token}"},
    )
    if message is not None:
        volunteer.edit_recovery_hash = hash_edit_token(token)
        volunteer.edit_recovery_requested_at = now
        db.commit()
    return message


def redeem_edit_link(db: Session, token: str) -> str | None:
    reserve_sqlite_writer(db)
    digest = hash_edit_token(token)
    volunteer = db.scalar(
        select(Volunteer).where(Volunteer.edit_recovery_hash == digest)
    )
    if volunteer is None:
        return None
    lock_for_update(db, volunteer)
    if (
        volunteer.edit_recovery_hash != digest
        or not _eligible(volunteer)
        or volunteer.edit_recovery_requested_at is None
        or utcnow() - _as_utc(volunteer.edit_recovery_requested_at) >= RECOVERY_LIFETIME
    ):
        return None
    edit_token = token_urlsafe(32)
    volunteer.edit_token_hash = hash_edit_token(edit_token)
    volunteer.edit_recovery_hash = None
    db.commit()
    return edit_token
