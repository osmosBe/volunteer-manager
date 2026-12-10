"""An isolated event invitation list, with no registration or mail side effects."""

from dataclasses import replace

from sqlalchemy import or_, select

from app.auth import permissions
from app.models import (
    Block,
    BlockStatus,
    EventInvitation,
    EventInvitationManager,
    EventStatus,
    Volunteer,
)
from app.models.core import utcnow
from app.services.email_addresses import validate_email_address
from app.services.event_archive import event_for_update
from app.services.future_contacts import contact_policy
from app.services.invitation_import import ImportPreviewError
from app.services.volunteers import deterministic_email_hash, normalize_email


def can_manage_invitations(db, event_id, actor):
    if permissions.has_permission(actor, "admin", db=db):
        return True
    if not actor.user_id or not permissions.has_permission(actor, "manager", db=db):
        return False
    return (
        db.scalar(
            select(EventInvitationManager.id).where(
                EventInvitationManager.event_id == event_id,
                EventInvitationManager.subject == actor.user_id,
            )
        )
        is not None
    )


def invitation_preview_rows(db, event_id, rows):
    addresses = {row.email for row in rows if row.status == "valid" and row.email}
    if not addresses:
        return rows
    hashes = {email: deterministic_email_hash(email) for email in addresses}
    registrations = set(
        db.scalars(
            select(Volunteer.email_normalized).where(
                Volunteer.event_id == event_id,
                Volunteer.email_normalized.in_(addresses),
            )
        )
    )
    listed = dict(
        db.execute(
            select(EventInvitation.email_hash, EventInvitation.opted_out_at).where(
                EventInvitation.event_id == event_id,
                EventInvitation.email_hash.in_(hashes.values()),
            )
        ).all()
    )
    restricted = set(
        db.scalars(
            select(Block.email_hash).where(
                Block.email_hash.in_(hashes.values()),
                Block.block_status.in_((BlockStatus.active, BlockStatus.under_review)),
                or_(Block.expires_at.is_(None), Block.expires_at > utcnow()),
            )
        )
    )

    def classify(row):
        if row.status != "valid" or not row.email:
            return row
        key = hashes[row.email]
        if key in restricted or listed.get(key) is not None:
            return replace(row, status="excluded")
        if row.email in registrations:
            return replace(row, status="registered")
        if key in listed:
            return replace(row, status="listed")
        return row

    return tuple(map(classify, rows))


def lock_invitation_event(db, event_id):
    event = event_for_update(db, event_id)
    if event is None or event.status in {EventStatus.archived, EventStatus.completed}:
        raise ImportPreviewError("Diese Veranstaltung kann nicht mehr geändert werden.")
    return event


def import_recipients(db, event_id, rows, *, source, assert_access=None):
    source = source.strip()
    if not source or len(source) > 160 or any(ord(char) < 32 for char in source):
        raise ImportPreviewError("Gib die Herkunft der Liste an (maximal 160 Zeichen).")
    contact_policy(db, lock=True)  # serialize with per-person retention
    lock_invitation_event(db, event_id)
    if assert_access is not None:
        assert_access()
    accepted = []
    statuses = invitation_preview_rows(db, event_id, rows)
    for row in statuses:
        if row.status == "valid" and row.email:
            accepted.append(
                EventInvitation(
                    event_id=event_id,
                    email_hash=deterministic_email_hash(row.email),
                    email=row.email,
                    first_name=row.first_name or None,
                    last_name=row.last_name or None,
                    source=source,
                )
            )
    db.add_all(accepted)
    db.commit()
    return len(accepted), len(statuses) - len(accepted)


def opt_out_invitation(db, event_id, email, *, assert_access=None):
    email = validate_email_address(normalize_email(email))
    contact_policy(db, lock=True)
    if event_for_update(db, event_id) is None:
        raise ImportPreviewError("Diese Veranstaltung ist nicht mehr verfügbar.")
    if assert_access is not None:
        assert_access()
    key = deterministic_email_hash(email)
    recipient = db.scalar(
        select(EventInvitation).where(
            EventInvitation.event_id == event_id, EventInvitation.email_hash == key
        )
    )
    if recipient is None:
        recipient = EventInvitation(event_id=event_id, email_hash=key)
        db.add(recipient)
    recipient.email = recipient.first_name = recipient.last_name = recipient.source = (
        None
    )
    if recipient.opted_out_at is None:
        recipient.opted_out_at = utcnow()
    db.commit()
