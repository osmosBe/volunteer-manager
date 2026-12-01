from hashlib import sha256

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database.session import lock_for_update
from app.models import Event, Volunteer


def event_email_in_use(db: Session, event: Event, email: str) -> bool:
    # Serialize claims across different shifts and across all application writers.
    # Older duplicate registrations retain their own links and assignments.
    lock_for_update(db, event)
    return (
        db.scalar(
            select(Volunteer.id)
            .where(Volunteer.event_id == event.id, Volunteer.email_normalized == email)
            .limit(1)
        )
        is not None
    )


def normalize_email(email: str) -> str:
    return email.strip().lower()


def deterministic_email_hash(email: str) -> str:
    return sha256(normalize_email(email).encode("utf-8")).hexdigest()
