"""One explicit event participation decision per registration."""

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database.session import reserve_sqlite_writer
from app.models import OutboxMessage, ShiftAssignment, Volunteer
from app.models.core import utcnow
from app.services.admin import AdminWorkflowError, record_audit
from app.services.mail_templates import (
    AUTOMATIC,
    DISABLED,
    MANUAL,
    PARTICIPATION_CONFIRMED,
    queue_templated_mail,
)


def _lock_registration(db: Session, volunteer_id: int) -> Volunteer | None:
    reserve_sqlite_writer(db)
    volunteer = db.scalar(
        select(Volunteer)
        .where(Volunteer.id == volunteer_id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )
    if volunteer is not None:
        # A concurrent shift cancellation or status change must have finished
        # before the decision. Refresh allocations even in a reused session.
        db.scalars(
            select(ShiftAssignment)
            .where(ShiftAssignment.volunteer_id == volunteer_id)
            .order_by(ShiftAssignment.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).all()
    return volunteer


def approve_participation(
    db: Session, volunteer: Volunteer, *, actor: str
) -> OutboxMessage | None:
    volunteer = _lock_registration(db, volunteer.id)
    if volunteer is None:
        raise AdminWorkflowError("Die Anmeldung wurde gelöscht.")
    if volunteer.participation_confirmed_at is not None:
        return None
    if reason := volunteer.participation_approval_block:
        raise AdminWorkflowError(reason)
    message = queue_templated_mail(db, volunteer, PARTICIPATION_CONFIRMED)
    if message is None:
        raise AdminWorkflowError(
            "Bitte zuerst die Mailvorlage „Teilnahme fix bestätigt“ aktivieren."
        )
    volunteer.participation_confirmed_at = utcnow()
    record_audit(
        db,
        action="participation.confirmed",
        entity_type="volunteer",
        entity_id=volunteer.id,
        actor=actor,
    )
    db.commit()
    return message


@dataclass(frozen=True)
class ConfirmationSnapshot:
    message_id: int
    created_at: datetime
    volunteer_id: int
    recipient: str

    @classmethod
    def from_message(cls, message: OutboxMessage, recipient: str):
        if message.kind != PARTICIPATION_CONFIRMED:
            return None
        return cls(message.id, message.created_at, message.volunteer_id, recipient)

    def matches_row(self):
        # SQLite can reuse a deleted message ID.
        return (
            (OutboxMessage.id == self.message_id)
            & (OutboxMessage.created_at == self.created_at)
            & (OutboxMessage.kind == PARTICIPATION_CONFIRMED)
            & (OutboxMessage.volunteer_id == self.volunteer_id)
        )

    def permits_handoff(self, db: Session) -> bool:
        # SMTP setup can outlast an address change or cancellation. Hold the
        # same registration lock as those edits through provider submission.
        volunteer = _lock_registration(db, self.volunteer_id)
        message = db.scalar(
            select(OutboxMessage)
            .where(self.matches_row())
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if message is None or message.sent_at is not None:
            db.rollback()
            return False
        if (
            volunteer is not None
            and volunteer.participation_confirmed_at is not None
            and not volunteer.participation_inactive
            and volunteer.participation_assignments_active
            and (
                not volunteer.participation_requires_verified_email
                or volunteer.email_verified_at is not None
            )
            and volunteer.email_normalized == self.recipient
            and message.recipient_email
            and message.recipient_email.strip().lower() == self.recipient
            and message.delivery_mode in (AUTOMATIC, MANUAL)
        ):
            return True
        message.attempted_at = None
        message.attempted_via = None
        message.delivery_mode = DISABLED
        message.last_error = "Anmeldung oder Empfängeradresse ist nicht mehr aktuell."
        db.commit()
        return False
