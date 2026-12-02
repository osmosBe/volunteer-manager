"""Public volunteer registration workflow.

The service deliberately owns all allocation decisions.  HTTP handlers only
collect input and render results, which keeps public and later admin workflows
on the same data-integrity rules.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
from secrets import token_urlsafe

from sqlalchemy import func, select
from sqlalchemy.orm import Session, joinedload

from app.database.session import lock_for_update, reserve_sqlite_writer
from app.models import (
    AgeGroup,
    AssignmentSource,
    AssignmentStatus,
    Event,
    EventStatus,
    OutboxMessage,
    Shift,
    ShiftAssignment,
    ShiftStatus,
    Volunteer,
    VolunteerStatus,
)
from app.models.core import utcnow
from app.services.email_addresses import EmailAddressError, validate_email_address
from app.services.future_contacts import (
    CONSENT_TEXT,
    contact_policy,
    grant_from_registration,
    withdraw_address,
)
from app.services.mail_links import mail_link_base_url
from app.services.mail_templates import (
    disable_pending_participation_mail,
    queue_templated_mail,
)
from app.services.shift_capacity import ACTIVE_ASSIGNMENT_STATUSES, available_places
from app.services.volunteers import deterministic_email_hash, event_email_in_use


class RegistrationError(ValueError):
    """Raised when a registration cannot safely be accepted."""

    def __init__(self, message: str, field_name: str | None = None):
        super().__init__(message)
        self.field_name = field_name


class DuplicateRegistration(RegistrationError):
    """An event registration already uses this address."""


EMAIL_VERIFICATION_TTL = timedelta(hours=72)
CONTACT_FIELD_LIMITS = {
    "first_name": 100,
    "last_name": 100,
    "phone": 50,
    "pronouns": 100,
    "guardian_info": 500,
}


@dataclass(frozen=True)
class RegistrationData:
    first_name: str
    last_name: str
    email: str
    contact_consent: bool
    phone: str | None = None
    pronouns: str | None = None
    age_group: AgeGroup = AgeGroup.adult
    birth_date: date | None = None
    emergency_contact_name: str | None = None
    emergency_contact_phone: str | None = None
    tshirt_size: str | None = None
    dietary_needs: str | None = None
    accessibility_needs: str | None = None
    experience: str | None = None
    notes: str | None = None
    future_contact_consent: bool = False
    privacy_version: str = "prototype-1"
    guardian_info: str | None = None


@dataclass(frozen=True)
class RegistrationResult:
    volunteer: Volunteer
    assignments: tuple[ShiftAssignment, ...]
    edit_token: str
    verification_message: OutboxMessage | None


def _validate_contact_field_lengths(data: RegistrationData) -> None:
    for field_name, max_length in CONTACT_FIELD_LIMITS.items():
        value = getattr(data, field_name)
        if value is not None and len(value.strip()) > max_length:
            raise RegistrationError(
                f"Dieses Feld darf maximal {max_length} Zeichen enthalten.",
                field_name,
            )


def hash_edit_token(token: str) -> str:
    return sha256(token.encode("utf-8")).hexdigest()


def issue_email_verification_token(volunteer: Volunteer) -> str:
    token = token_urlsafe(32)
    volunteer.email_verified_at = None
    volunteer.email_verification_token_hash = hash_edit_token(token)
    volunteer.email_verification_sent_at = utcnow()
    return token


def verify_email_token(
    db: Session,
    token: str,
    *,
    on_new_message: Callable[[OutboxMessage], None] | None = None,
) -> Volunteer | None:
    if not token:
        return None
    contact_policy(db, lock=True)
    volunteer = db.scalar(
        select(Volunteer)
        .where(Volunteer.email_verification_token_hash == hash_edit_token(token))
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if volunteer is None:
        return None
    if volunteer.email_verification_sent_at is None or (
        utcnow() - _as_utc(volunteer.email_verification_sent_at)
        > EMAIL_VERIFICATION_TTL
    ):
        volunteer.email_verification_token_hash = None
        volunteer.email_verification_sent_at = None
        db.commit()
        return None
    volunteer.email_verified_at = utcnow()
    volunteer.email_verification_token_hash = None
    volunteer.email_verification_sent_at = None
    guardian_message = None
    if volunteer.age_group != AgeGroup.adult and not volunteer.guardian_approved_at:
        guardian_message = queue_templated_mail(db, volunteer, "guardian_consent")
    grant_from_registration(db, volunteer)
    db.commit()
    if guardian_message is not None and on_new_message is not None:
        on_new_message(guardian_message)
    return volunteer


def _as_utc(value: datetime) -> datetime:
    """Normalize timestamps across SQLite and PostgreSQL for safe comparisons."""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _validate_event_is_open(event: Event) -> None:
    now = utcnow()
    if not event.is_public or event.status != EventStatus.registration_open:
        raise RegistrationError(
            "Die Anmeldung für diese Veranstaltung ist nicht geöffnet."
        )
    if event.registration_opens_at and _as_utc(event.registration_opens_at) > now:
        raise RegistrationError(
            "Die Anmeldung für diese Veranstaltung hat noch nicht begonnen."
        )
    if event.registration_closes_at and _as_utc(event.registration_closes_at) < now:
        raise RegistrationError(
            "Die Anmeldung für diese Veranstaltung ist bereits geschlossen."
        )


def _selected_shifts(db: Session, event: Event, shift_ids: list[int]) -> list[Shift]:
    unique_ids = list(dict.fromkeys(shift_ids))
    if not unique_ids:
        raise RegistrationError("Bitte wähle mindestens eine Schicht aus.", "shift_ids")
    if len(unique_ids) != len(shift_ids):
        raise RegistrationError("Eine Schicht wurde mehrfach ausgewählt.", "shift_ids")

    shifts = list(
        db.scalars(
            select(Shift)
            .where(Shift.event_id == event.id, Shift.id.in_(unique_ids))
            .order_by(Shift.id)
            .with_for_update(of=Shift)
            .execution_options(populate_existing=True)
            .options(joinedload(Shift.role))
        )
    )
    if len(shifts) != len(unique_ids):
        raise RegistrationError(
            "Mindestens eine ausgewählte Schicht ist ungültig.", "shift_ids"
        )
    if any(shift.status != ShiftStatus.open for shift in shifts):
        raise RegistrationError(
            "Mindestens eine ausgewählte Schicht ist nicht mehr offen.", "shift_ids"
        )

    ordered = sorted(shifts, key=lambda shift: shift.starts_at)
    for previous, current in zip(ordered, ordered[1:], strict=False):
        if _as_utc(previous.ends_at) > _as_utc(current.starts_at):
            raise RegistrationError(
                "Die ausgewählten Schichten überschneiden sich zeitlich.",
                "shift_ids",
            )
    return ordered


def _assignment_status(db: Session, shift: Shift) -> AssignmentStatus:
    if available_places(db, shift) > 0:
        return AssignmentStatus.confirmed

    if shift.waitlist_capacity is None:
        raise RegistrationError(
            f"Die Schicht „{shift.title}“ ist bereits voll.", "shift_ids"
        )

    waitlist_count = (
        db.scalar(
            select(func.count(ShiftAssignment.id)).where(
                ShiftAssignment.shift_id == shift.id,
                ShiftAssignment.assignment_status == AssignmentStatus.waitlisted,
            )
        )
        or 0
    )
    if waitlist_count >= shift.waitlist_capacity:
        raise RegistrationError(
            f"Die Warteliste für „{shift.title}“ ist voll.", "shift_ids"
        )
    return AssignmentStatus.waitlisted


def age_on_date(birth_date: date, reference_date: date) -> int:
    return (
        reference_date.year
        - birth_date.year
        - (
            (reference_date.month, reference_date.day)
            < (birth_date.month, birth_date.day)
        )
    )


def validate_participant_age(
    event: Event, shifts: list[Shift], birth_date: date | None
) -> AgeGroup:
    if birth_date is None:
        raise RegistrationError("Bitte gib dein Geburtsdatum an.", "birth_date")
    if birth_date > utcnow().date():
        raise RegistrationError(
            "Das Geburtsdatum darf nicht in der Zukunft liegen.", "birth_date"
        )
    reference_date = event.starts_at.date() if event.starts_at else utcnow().date()
    age = age_on_date(birth_date, reference_date)
    if age < 0:
        raise RegistrationError(
            "Das Geburtsdatum darf nicht in der Zukunft liegen.", "birth_date"
        )
    if age < 18 and not event.allows_minors:
        raise RegistrationError(
            "Bei dieser Veranstaltung ist eine Teilnahme erst ab 18 Jahren möglich.",
            "birth_date",
        )
    if age < 18:
        disallowed = [shift.title for shift in shifts if not shift.allows_minors]
        if disallowed:
            raise RegistrationError(
                "Mindestens eine ausgewählte Schicht ist nicht für unter 18-Jährige "
                "freigegeben: " + ", ".join(disallowed),
                "shift_ids",
            )
    if age < 16:
        return AgeGroup.under_16
    if age < 18:
        return AgeGroup.age_16_17
    return AgeGroup.adult


def create_registration(
    db: Session, event: Event, data: RegistrationData, shift_ids: list[int]
) -> RegistrationResult:
    """Persist a public registration and return its one-time edit token.

    The normalized address identifies an event registration. Access requires its token.
    """
    if not data.contact_consent:
        raise RegistrationError(
            "Bitte stimme der Kontaktaufnahme für diese Veranstaltung zu.",
            "contact_consent",
        )
    for field_name, value, message in (
        ("first_name", data.first_name, "Bitte gib deinen Vornamen ein."),
        ("last_name", data.last_name, "Bitte gib deinen Nachnamen ein."),
        ("email", data.email, "Bitte gib deine E-Mail-Adresse ein."),
    ):
        if not value.strip():
            raise RegistrationError(message, field_name)
    _validate_contact_field_lengths(data)

    reserve_sqlite_writer(db)
    try:
        email = validate_email_address(data.email)
    except EmailAddressError as exc:
        raise RegistrationError(str(exc), "email") from exc
    duplicate = event_email_in_use(db, event, email)
    _validate_event_is_open(event)
    shifts = _selected_shifts(db, event, shift_ids)
    age_group = validate_participant_age(event, shifts, data.birth_date)
    statuses = {shift.id: _assignment_status(db, shift) for shift in shifts}
    if duplicate:
        raise DuplicateRegistration("Anmeldung bereits erfasst.")
    edit_token = token_urlsafe(32)
    volunteer = Volunteer(
        event=event,
        first_name=data.first_name.strip(),
        last_name=data.last_name.strip(),
        email=email,
        email_normalized=email,
        email_hash=deterministic_email_hash(email),
        contact_consent=True,
        future_contact_consent=data.future_contact_consent,
        future_contact_consented_at=utcnow() if data.future_contact_consent else None,
        future_contact_text=CONSENT_TEXT if data.future_contact_consent else None,
        consented_at=utcnow(),
        privacy_version=data.privacy_version,
        edit_token_hash=hash_edit_token(edit_token),
        status=VolunteerStatus.submitted,
        participation_source="public",
        participation_requested_at=utcnow(),
        phone=(data.phone.strip() or None) if data.phone is not None else None,
        pronouns=(data.pronouns.strip() or None) if data.pronouns is not None else None,
        age_group=age_group,
        birth_date=data.birth_date,
        guardian_info=(
            (data.guardian_info or "").strip() or None
            if age_group != AgeGroup.adult
            else None
        ),
        emergency_contact_name=data.emergency_contact_name,
        emergency_contact_phone=data.emergency_contact_phone,
        tshirt_size=data.tshirt_size,
        dietary_needs=data.dietary_needs,
        accessibility_needs=data.accessibility_needs,
        experience=data.experience,
        notes=data.notes,
    )
    verification_token = issue_email_verification_token(volunteer)
    db.add(volunteer)
    db.flush()

    assignments = tuple(
        ShiftAssignment(
            volunteer=volunteer,
            shift=shift,
            assignment_status=statuses[shift.id],
            source=AssignmentSource.public,
            registered_at=utcnow(),
            confirmed_at=(
                utcnow() if statuses[shift.id] == AssignmentStatus.confirmed else None
            ),
        )
        for shift in shifts
    )
    db.add_all(assignments)
    base_url = mail_link_base_url(db)
    verification_message = queue_templated_mail(
        db,
        volunteer,
        "email_verification",
        {
            "verification_url": (
                f"{base_url}/anmeldung/email-bestaetigen/{verification_token}"
            ),
            "edit_url": f"{base_url}/anmeldung/{edit_token}/bestaetigung",
        },
    )
    db.commit()
    db.refresh(volunteer)
    return RegistrationResult(volunteer, assignments, edit_token, verification_message)


def get_volunteer_by_edit_token(db: Session, token: str) -> Volunteer | None:
    if not token:
        return None
    return db.scalar(
        select(Volunteer)
        .where(
            Volunteer.edit_token_hash == hash_edit_token(token),
            Volunteer.edit_token_revoked_at.is_(None),
        )
        .options(joinedload(Volunteer.assignments).joinedload(ShiftAssignment.shift))
    )


def update_registration(
    db: Session, volunteer: Volunteer, data: RegistrationData, shift_ids: list[int]
) -> tuple[ShiftAssignment, ...]:
    """Update contact details and replace the public shift selection safely."""
    if not data.contact_consent:
        raise RegistrationError(
            "Bitte stimme der Kontaktaufnahme für diese Veranstaltung zu.",
            "contact_consent",
        )
    for field_name, value, message in (
        ("first_name", data.first_name, "Bitte gib deinen Vornamen ein."),
        ("last_name", data.last_name, "Bitte gib deinen Nachnamen ein."),
        ("email", data.email, "Bitte gib deine E-Mail-Adresse ein."),
    ):
        if not value.strip():
            raise RegistrationError(message, field_name)
    _validate_contact_field_lengths(data)

    contact_policy(db, lock=True)
    lock_for_update(db, volunteer)
    event = db.get(Event, volunteer.event_id)
    if event is None:
        raise RegistrationError("Die Veranstaltung wurde nicht gefunden.")
    try:
        email = validate_email_address(data.email)
    except EmailAddressError as exc:
        raise RegistrationError(str(exc), "email") from exc
    previous_email = volunteer.email_normalized
    if email != previous_email and event_email_in_use(db, event, email):
        raise RegistrationError(
            "Diese Adresse kann für die Änderung nicht verwendet werden.", "email"
        )
    _validate_event_is_open(event)
    shifts = _selected_shifts(db, event, shift_ids)
    age_group = validate_participant_age(event, shifts, data.birth_date)
    if (
        volunteer.age_group != AgeGroup.adult
        and age_group == AgeGroup.adult
        and volunteer.birth_date != data.birth_date
    ):
        raise RegistrationError(
            "Bitte lass die Änderung auf 18+ vom Veranstaltungsteam prüfen.",
            "birth_date",
        )
    selected_ids = {shift.id for shift in shifts}
    active_assignments = {
        assignment.shift_id: assignment
        for assignment in volunteer.assignments
        if assignment.assignment_status in ACTIVE_ASSIGNMENT_STATUSES
        or assignment.assignment_status == AssignmentStatus.waitlisted
    }
    assignments_by_shift = {
        assignment.shift_id: assignment for assignment in volunteer.assignments
    }

    # Free removed selections before calculating capacity for new selections.
    for shift_id, assignment in active_assignments.items():
        if shift_id not in selected_ids:
            assignment.assignment_status = AssignmentStatus.cancelled
            assignment.cancelled_at = utcnow()

    assignments: list[ShiftAssignment] = []
    for shift in shifts:
        existing = active_assignments.get(shift.id)
        if existing is not None:
            assignments.append(existing)
            continue
        cancelled_assignment = assignments_by_shift.get(shift.id)
        if cancelled_assignment is not None:
            status = _assignment_status(db, shift)
            cancelled_assignment.assignment_status = status
            cancelled_assignment.cancelled_at = None
            cancelled_assignment.confirmed_at = (
                utcnow() if status == AssignmentStatus.confirmed else None
            )
            assignments.append(cancelled_assignment)
            continue
        status = _assignment_status(db, shift)
        assignment = ShiftAssignment(
            volunteer=volunteer,
            shift=shift,
            assignment_status=status,
            source=AssignmentSource.public,
            registered_at=utcnow(),
            confirmed_at=utcnow() if status == AssignmentStatus.confirmed else None,
        )
        db.add(assignment)
        assignments.append(assignment)

    if (
        volunteer.first_name != data.first_name.strip()
        or volunteer.last_name != data.last_name.strip()
        or volunteer.birth_date != data.birth_date
        or volunteer.email_normalized != email
        or volunteer.age_group != age_group
    ):
        volunteer.guardian_approved_at = None
    if volunteer.birth_date != data.birth_date:
        volunteer.birth_date_verified = False
    previous_consent = volunteer.future_contact_consent
    if (
        volunteer.email_verified_at
        and previous_consent
        and (email != previous_email or not data.future_contact_consent)
    ):
        withdraw_address(db, previous_email)
    volunteer.first_name = data.first_name.strip()
    volunteer.last_name = data.last_name.strip()
    volunteer.email = email
    volunteer.email_normalized = email
    volunteer.email_hash = deterministic_email_hash(email)
    volunteer.phone = (data.phone.strip() or None) if data.phone is not None else None
    volunteer.pronouns = (
        (data.pronouns.strip() or None) if data.pronouns is not None else None
    )
    if (
        volunteer.age_group == AgeGroup.adult
        and age_group != AgeGroup.adult
        and volunteer.email_verified_at is not None
        and email == previous_email
    ):
        queue_templated_mail(db, volunteer, "guardian_consent")
    volunteer.birth_date = data.birth_date
    volunteer.age_group = age_group
    volunteer.contact_consent = True
    volunteer.future_contact_consent = data.future_contact_consent
    if data.future_contact_consent and (
        not previous_consent or email != previous_email
    ):
        volunteer.future_contact_consented_at = utcnow()
        volunteer.future_contact_text = CONSENT_TEXT
    if not data.future_contact_consent:
        volunteer.future_contact_consented_at = None
        volunteer.future_contact_text = None
    if data.future_contact_consent and not previous_consent and email == previous_email:
        grant_from_registration(db, volunteer)
    queue_templated_mail(db, volunteer, "registration_updated")
    if email != previous_email:
        disable_pending_participation_mail(
            db, volunteer.id, "durch E-Mail-Änderung ersetzt"
        )
        volunteer.edit_recovery_hash = None
        volunteer.edit_recovery_requested_at = None
        pending_verifications = db.scalars(
            select(OutboxMessage).where(
                OutboxMessage.volunteer_id == volunteer.id,
                OutboxMessage.kind.in_(
                    [
                        "email_verification",
                        "email_changed_verification",
                        "edit_link_recovery",
                        "guardian_consent",
                    ]
                ),
                OutboxMessage.sent_at.is_(None),
            )
        )
        for pending in pending_verifications:
            pending.delivery_mode = "disabled"
            pending.last_error = "durch E-Mail-Änderung ersetzt"
        verification_token = issue_email_verification_token(volunteer)
        queue_templated_mail(
            db,
            volunteer,
            "email_changed_verification",
            {
                "verification_url": (
                    f"{mail_link_base_url(db)}/anmeldung/"
                    f"email-bestaetigen/{verification_token}"
                )
            },
        )
    db.commit()
    db.refresh(volunteer)
    return tuple(assignments)


def cancel_assignment(db: Session, volunteer: Volunteer, assignment_id: int) -> None:
    lock_for_update(db, volunteer)
    assignment = db.scalar(
        select(ShiftAssignment).where(
            ShiftAssignment.id == assignment_id,
            ShiftAssignment.volunteer_id == volunteer.id,
        )
    )
    if assignment is None or assignment.assignment_status == AssignmentStatus.cancelled:
        raise RegistrationError("Die ausgewählte Anmeldung wurde nicht gefunden.")
    assignment.assignment_status = AssignmentStatus.cancelled
    assignment.cancelled_at = utcnow()
    if (
        volunteer.participation_confirmed_at
        and not volunteer.participation_assignments_active
    ):
        disable_pending_participation_mail(db, volunteer.id, "Alle Schichten abgesagt")
    queue_templated_mail(
        db,
        volunteer,
        "registration_cancellation",
        {"shift_title": assignment.shift.title},
    )
    db.commit()
