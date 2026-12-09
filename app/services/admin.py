"""Administrative workflows with explicit history and privacy safeguards."""

import json
from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.database.session import lock_for_update
from app.models import (
    AssignmentSource,
    AssignmentStatus,
    AuditLog,
    OutboxMessage,
    Shift,
    ShiftAssignment,
    ShiftStatus,
    Volunteer,
    VolunteerStatus,
)
from app.models.core import utcnow
from app.services.mail_templates import (
    DISABLED,
    disable_pending_participation_mail,
    queue_templated_mail,
)
from app.services.shift_capacity import (
    ACTIVE_ASSIGNMENT_STATUSES,
    OCCUPIED_STATUSES,
    available_places,
)


class AdminWorkflowError(ValueError):
    pass


def record_audit(
    db: Session,
    *,
    action: str,
    entity_type: str,
    entity_id: int | str | None,
    changes: dict[str, object] | None = None,
    actor: str = "demo-admin",
) -> AuditLog:
    entry = AuditLog(
        actor_user_id=actor,
        actor_name=actor,
        action=action,
        entity_type=entity_type,
        entity_id=str(entity_id) if entity_id is not None else None,
        metadata_json=json.dumps(changes or {}, ensure_ascii=False, default=str),
    )
    db.add(entry)
    return entry


def change_assignment_status(
    db: Session, assignment: ShiftAssignment, new_status: AssignmentStatus
) -> ShiftAssignment:
    shift = assignment.shift
    lock_for_update(db, shift)
    lock_for_update(db, assignment)
    if (
        new_status == AssignmentStatus.confirmed
        and assignment.assignment_status not in OCCUPIED_STATUSES
        and available_places(db, shift) == 0
    ):
        raise AdminWorkflowError(
            "Die Schicht ist voll. Bitte auf Warteliste setzen oder Kapazität erhöhen."
        )
    _set_assignment_status(db, assignment, new_status)
    db.commit()
    return assignment


def _set_assignment_status(
    db: Session, assignment: ShiftAssignment, new_status: AssignmentStatus
) -> None:
    old_status = assignment.assignment_status
    if new_status == AssignmentStatus.checked_in:
        raise AdminWorkflowError("Check-in muss über den Check-in-Modus erfolgen.")
    assignment.assignment_status = new_status
    if new_status == AssignmentStatus.confirmed:
        assignment.confirmed_at = utcnow()
        assignment.cancelled_at = None
    elif new_status == AssignmentStatus.cancelled:
        assignment.cancelled_at = utcnow()
    record_audit(
        db,
        action="assignment.status_changed",
        entity_type="shift_assignment",
        entity_id=assignment.id,
        changes={"from": old_status.value, "to": new_status.value},
    )


def assign_volunteer(
    db: Session,
    volunteer: Volunteer,
    shift: Shift,
    *,
    status: AssignmentStatus = AssignmentStatus.confirmed,
    override_conflict: bool = False,
) -> ShiftAssignment:
    lock_for_update(db, volunteer)
    lock_for_update(db, shift)
    if volunteer.event_id != shift.event_id:
        raise AdminWorkflowError(
            "Person und Schicht gehören nicht zur selben Veranstaltung."
        )
    existing = db.scalar(
        select(ShiftAssignment).where(
            ShiftAssignment.volunteer_id == volunteer.id,
            ShiftAssignment.shift_id == shift.id,
        )
    )
    if existing is not None:
        return change_assignment_status(db, existing, status)
    conflicts = [
        item
        for item in volunteer.assignments
        if item.assignment_status in ACTIVE_ASSIGNMENT_STATUSES
        and item.shift.starts_at < shift.ends_at
        and item.shift.ends_at > shift.starts_at
    ]
    if conflicts and not override_conflict:
        names = ", ".join(item.shift.title for item in conflicts)
        raise AdminWorkflowError(
            f"Zeitkonflikt mit {names}. Für das Übersteuern ist eine "
            "zweite Bestätigung nötig."
        )
    if status == AssignmentStatus.confirmed and available_places(db, shift) == 0:
        raise AdminWorkflowError(
            "Die Schicht ist voll. Bitte auf Warteliste setzen oder Kapazität erhöhen."
        )
    assignment = ShiftAssignment(
        volunteer=volunteer,
        shift=shift,
        assignment_status=status,
        source=AssignmentSource.admin,
        registered_at=utcnow(),
        confirmed_at=utcnow() if status == AssignmentStatus.confirmed else None,
    )
    db.add(assignment)
    db.flush()
    record_audit(
        db,
        action="assignment.created",
        entity_type="shift_assignment",
        entity_id=assignment.id,
        changes={
            "status": status.value,
            "conflict_overridden": bool(conflicts and override_conflict),
        },
    )
    db.commit()
    return assignment


def promote_first_waitlisted(db: Session, shift: Shift) -> ShiftAssignment:
    lock_for_update(db, shift)
    if shift.status in {ShiftStatus.closed, ShiftStatus.cancelled}:
        raise AdminWorkflowError(
            "Für geschlossene oder abgesagte Schichten ist kein Nachrücken möglich."
        )
    if available_places(db, shift) == 0:
        raise AdminWorkflowError("Die Schicht hat derzeit keinen freien Platz.")
    assignment = db.scalar(
        select(ShiftAssignment)
        .where(
            ShiftAssignment.shift_id == shift.id,
            ShiftAssignment.assignment_status == AssignmentStatus.waitlisted,
        )
        .order_by(ShiftAssignment.registered_at, ShiftAssignment.id)
        .limit(1)
        .with_for_update(of=ShiftAssignment)
        .execution_options(populate_existing=True)
    )
    if assignment is None:
        raise AdminWorkflowError("Für diese Schicht gibt es keine Warteliste.")
    _set_assignment_status(db, assignment, AssignmentStatus.confirmed)
    queue_templated_mail(
        db,
        assignment.volunteer,
        "waitlist_promoted",
        {"shift_title": shift.title},
    )
    db.commit()
    return assignment


def reject_volunteer(
    db: Session, volunteer: Volunteer, reason: str
) -> OutboxMessage | None:
    clean_reason = reason.strip()
    if not clean_reason:
        raise AdminWorkflowError("Für eine Ablehnung ist eine Begründung erforderlich.")
    lock_for_update(db, volunteer)
    disable_pending_participation_mail(db, volunteer.id, "Anmeldung abgelehnt")
    previous_status = volunteer.status
    volunteer.status = VolunteerStatus.rejected
    volunteer.edit_token_revoked_at = utcnow()
    volunteer.edit_recovery_hash = None
    volunteer.edit_recovery_requested_at = None
    for assignment in volunteer.assignments:
        if assignment.assignment_status not in {
            AssignmentStatus.cancelled,
            AssignmentStatus.rejected,
            AssignmentStatus.attended,
            AssignmentStatus.no_show,
        }:
            assignment.assignment_status = AssignmentStatus.rejected
            assignment.cancelled_at = utcnow()
    message = queue_templated_mail(
        db,
        volunteer,
        "registration_rejected",
        {"reason": clean_reason},
    )
    record_audit(
        db,
        action="volunteer.rejected",
        entity_type="volunteer",
        entity_id=volunteer.id,
        changes={"from": previous_status.value, "reason": clean_reason},
    )
    db.commit()
    return message


def anonymize_volunteer(db: Session, volunteer: Volunteer) -> Volunteer:
    """Irreversibly remove personal data while preserving deployment statistics."""
    from app.models import FutureContact
    from app.services.future_contacts import (
        contact_ids_losing_source,
        contact_policy,
        reassign_contact_sources,
    )

    contact_policy(db, lock=True)
    lock_for_update(db, volunteer)
    volunteer.participation_source = None
    volunteer.participation_requested_at = None
    volunteer.participation_confirmed_at = None
    volunteer.guardian_info = None
    volunteer.guardian_document = None
    volunteer.guardian_document_digest = None
    volunteer.guardian_approved_at = None
    # Mail snapshots have their own copies of addresses, names and bearer links.
    # Include older anonymized records when an operator repeats this action.
    db.execute(
        update(OutboxMessage)
        .where(OutboxMessage.volunteer_id == volunteer.id)
        .values(
            recipient_email=None,
            subject="Anonymisiert",
            body="",
            html_body=None,
            blank_guardian_form=None,
            last_error=None,
            delivery_mode=DISABLED,
        )
    )
    if volunteer.anonymized_at is not None:
        db.commit()
        return volunteer
    for contact_id in contact_ids_losing_source(db, [volunteer.id]):
        db.delete(db.get(FutureContact, contact_id))
    reassign_contact_sources(db, [volunteer.id])
    volunteer.future_contact_consent = False
    volunteer.future_contact_text = None
    volunteer.future_contact_consented_at = None
    marker = f"anonym-{volunteer.id}@example.invalid"
    volunteer.first_name = "Anonymisiert"
    volunteer.last_name = f"#{volunteer.id}"
    volunteer.pronouns = None
    volunteer.email = marker
    volunteer.email_normalized = marker
    volunteer.email_hash = f"anonymized-{volunteer.id}"
    volunteer.email_verified_at = None
    volunteer.email_verification_token_hash = None
    volunteer.email_verification_sent_at = None
    volunteer.phone = None
    volunteer.birth_date = None
    volunteer.birth_date_verified = False
    volunteer.emergency_contact_name = None
    volunteer.emergency_contact_phone = None
    volunteer.tshirt_size = None
    volunteer.food_choice = None
    volunteer.dietary_needs = None
    volunteer.accessibility_needs = None
    volunteer.experience = None
    volunteer.notes = None
    volunteer.internal_note = None
    volunteer.edit_token_hash = None
    volunteer.edit_token_revoked_at = utcnow()
    volunteer.edit_recovery_hash = None
    volunteer.edit_recovery_requested_at = None
    volunteer.anonymized_at = utcnow()
    volunteer.status = VolunteerStatus.deleted_operational_data
    volunteer.custom_fields.clear()
    for file_record in list(volunteer.files):
        db.delete(file_record)
    record_audit(
        db,
        action="volunteer.anonymized",
        entity_type="volunteer",
        entity_id=volunteer.id,
        changes={"anonymized_at": datetime.isoformat(volunteer.anonymized_at)},
    )
    db.commit()
    return volunteer
