"""Event archival and reviewed retention starts for historical registrations."""

import hashlib
import json
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database.session import reserve_sqlite_writer
from app.models import AuditLog, Event, EventStatus
from app.models.core import utcnow
from app.services.future_contacts import as_utc


def event_for_update(db: Session, ident: int) -> Event | None:
    reserve_sqlite_writer(db)
    return db.scalar(
        select(Event)
        .where(Event.id == ident)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def set_publication(event: Event, status: EventStatus, public: bool) -> None:
    if status != EventStatus.archived:
        event.archived_at = None
    elif event.status != EventStatus.archived:
        event.archived_at = utcnow()
    event.status = status
    event.is_public = public and status != EventStatus.archived


def archive_evidence(db: Session, event: Event) -> AuditLog | None:
    """The latest recorded event state can prove it was archived by that time."""
    if event.status != EventStatus.archived or event.archived_at is not None:
        return None
    entry = db.scalar(
        select(AuditLog)
        .where(
            AuditLog.entity_type == "event",
            AuditLog.entity_id == str(event.id),
            AuditLog.action.in_(("event.created", "event.updated", "event.archived")),
            AuditLog.created_at >= event.created_at,
        )
        .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
        .limit(1)
    )
    if entry is None or as_utc(entry.created_at) > utcnow():
        return None
    if entry.action == "event.archived":
        return entry
    try:
        changes = json.loads(entry.metadata_json or "{}")
    except ValueError:
        return None
    if (
        isinstance(changes, dict)
        and changes.get("status") == EventStatus.archived.value
    ):
        return entry
    return None


def due_date(start, policy):
    if start is None or policy is None or policy.mode == "off":
        return None
    return as_utc(start) + timedelta(days=policy.days)


def review_key(event, policy):
    parts = [
        event.id,
        as_utc(event.created_at).isoformat(),
        as_utc(event.updated_at).isoformat(),
    ]
    if policy:
        parts.extend((policy.days, policy.mode))
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()
