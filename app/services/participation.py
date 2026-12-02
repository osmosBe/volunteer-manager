"""One explicit event participation decision per registration."""

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database.session import reserve_sqlite_writer
from app.models import Briefing, Event, OutboxMessage, Shift, ShiftAssignment, Volunteer
from app.models.core import BriefingPublication, utcnow
from app.services.admin import AdminWorkflowError, record_audit
from app.services.future_contacts import contact_policy
from app.services.mail_templates import (
    AUTOMATIC,
    BRIEFING_PUBLISHED,
    DISABLED,
    MANUAL,
    PARTICIPATION_CONFIRMED,
    queue_templated_mail,
)


def _lock_registration(
    db: Session, volunteer_id: int, *, lock_shifts: bool = False
) -> Volunteer | None:
    reserve_sqlite_writer(db)
    volunteer = db.scalar(
        select(Volunteer)
        .where(Volunteer.id == volunteer_id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )
    if volunteer is not None:
        if lock_shifts:
            # Shift edits lock the shift before its assignments. Hold the
            # current role and status on each assigned shift through delivery.
            db.scalars(
                select(Shift)
                .join(ShiftAssignment)
                .where(ShiftAssignment.volunteer_id == volunteer_id)
                .order_by(Shift.id)
                .with_for_update(read=True, of=Shift)
                .execution_options(populate_existing=True)
            ).all()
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
class EventMailSnapshot:
    message_id: int
    created_at: datetime
    volunteer_id: int
    recipient: str
    kind: str
    briefing_key: str | None

    @classmethod
    def from_message(cls, message: OutboxMessage, recipient: str):
        if message.kind not in (PARTICIPATION_CONFIRMED, BRIEFING_PUBLISHED):
            return None
        return cls(
            message.id,
            message.created_at,
            message.volunteer_id,
            recipient,
            message.kind,
            message.briefing_publication_key,
        )

    def matches_row(self):
        # SQLite can reuse a deleted message ID.
        return (
            (OutboxMessage.id == self.message_id)
            & (OutboxMessage.created_at == self.created_at)
            & (OutboxMessage.kind == self.kind)
            & (OutboxMessage.briefing_publication_key == self.briefing_key)
            & (OutboxMessage.volunteer_id == self.volunteer_id)
        )

    def _current_briefing(self, db: Session) -> Briefing | None:
        # Address changes / erasure also acquire the contact policy first.
        contact_policy(db, lock=True)
        return db.scalar(
            select(Briefing)
            .join(Event, Event.id == Briefing.event_id)
            .join(BriefingPublication, BriefingPublication.briefing_id == Briefing.id)
            .where(
                BriefingPublication.key == self.briefing_key,
                BriefingPublication.version == Briefing.version,
            )
            .with_for_update(read=True, of=(Event, Briefing))
            .execution_options(populate_existing=True)
        )

    def permits_handoff(self, db: Session) -> bool:
        # SMTP setup can outlast an address change or cancellation. Hold the
        # same registration lock as those edits through provider submission.
        from app.services.briefing_mail import matches_audience, ready_for_publication

        briefing = (
            self._current_briefing(db) if self.kind == BRIEFING_PUBLISHED else None
        )
        volunteer = _lock_registration(
            db, self.volunteer_id, lock_shifts=briefing is not None
        )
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
            and (
                self.kind != BRIEFING_PUBLISHED
                or (
                    briefing is not None
                    and ready_for_publication(briefing)
                    and matches_audience(briefing, volunteer)
                )
            )
        ):
            return True
        message.attempted_at = None
        message.attempted_via = None
        message.delivery_mode = DISABLED
        message.last_error = (
            "Briefing oder Empfängerkreis ist nicht mehr aktuell."
            if self.kind == BRIEFING_PUBLISHED
            else "Anmeldung oder Empfängeradresse ist nicht mehr aktuell."
        )
        db.commit()
        return False
