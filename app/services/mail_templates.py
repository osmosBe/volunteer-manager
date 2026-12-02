"""Admin-configurable mail templates and delivery rules."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.models import MailTemplate, OutboxMessage, Volunteer
from app.services.mail_layout import (
    PLACEHOLDER_PATTERN,
    render_mail_body,
    render_template,
)

BRIEFING_PUBLISHED = "briefing_published"
PARTICIPATION_CONFIRMED = "participation_confirmed"
AUTOMATIC = "automatic"
MANUAL = "manual"
DISABLED = "disabled"
DELIVERY_MODES = {AUTOMATIC, MANUAL, DISABLED}
ALLOWED_PLACEHOLDERS = {
    "first_name",
    "last_name",
    "event_name",
    "verification_url",
    "edit_url",
    "shift_title",
    "reason",
    "contact_email",
    "briefing_title",
    "briefing_text",
    "briefing_version",
    "pronouns",
    "opportunity_text",
    "opportunity_subject",
    "renewal_url",
    "withdrawal_url",
    "expiry_date",
}


@dataclass(frozen=True)
class TemplateDefinition:
    key: str
    name: str
    trigger_description: str
    subject: str
    body: str
    delivery_mode: str


DEFAULT_TEMPLATES = (
    TemplateDefinition(
        key=BRIEFING_PUBLISHED,
        name="Briefing veröffentlicht",
        trigger_description=("Bei Veröffentlichung im Briefingbereich."),
        subject="Briefing: {briefing_title}",
        body=(
            "Hallo {first_name},\n\nhier ist dein Briefing für {event_name}.\n\n"
            "{briefing_title} · Version {briefing_version}\n{briefing_text}\n\n"
            "Dein Veranstaltungsteam"
        ),
        delivery_mode=AUTOMATIC,
    ),
    TemplateDefinition(
        key="contact_renewal",
        name="Erinnerungsmail zur Kontaktverlängerung",
        trigger_description="Vor der regulären Löschung eines Wiederkontakts.",
        subject="Möchtest du weiterhin von uns hören?",
        body=(
            "Dein Kontakt wird am {expiry_date} zur Löschung fällig. Wenn du "
            "weiterhin von uns hören möchtest, bestätige das hier: {renewal_url}\n\n"
            "Dabei bleiben deine E-Mail-Adresse, freiwillige Anrede bzw. Pronomen "
            "und dein Einwilligungsnachweis erhalten. Widerrufen: {withdrawal_url}"
        ),
        delivery_mode=AUTOMATIC,
    ),
    TemplateDefinition(
        key="future_opportunity",
        name="Weitere Ehrenamtsmöglichkeiten",
        trigger_description="Wenn das Volunteer-Management eine Aussendung freigibt.",
        subject="{opportunity_subject}",
        body="{opportunity_text}\n\nEinwilligung widerrufen: {withdrawal_url}",
        delivery_mode=AUTOMATIC,
    ),
    TemplateDefinition(
        key="email_verification",
        name="E-Mail-Adresse bestätigen",
        trigger_description=(
            "Nach einer öffentlichen Anmeldung und nach Änderung der E-Mail-Adresse."
        ),
        subject="E-Mail für {event_name} bestätigen",
        body=(
            "Hallo {first_name},\n\n"
            "deine Anmeldung für {event_name} wurde erfasst. Bitte bestätige "
            "deine E-Mail-Adresse:\n{verification_url}\n\n"
            "Deine Anmeldung verwalten:\n{edit_url}\n\nDein Veranstaltungsteam"
        ),
        delivery_mode=AUTOMATIC,
    ),
    TemplateDefinition(
        key="email_changed_verification",
        name="Geänderte E-Mail-Adresse bestätigen",
        trigger_description="Nach Änderung der E-Mail-Adresse einer Anmeldung.",
        subject="Neue E-Mail-Adresse für {event_name} bestätigen",
        body=(
            "Hallo {first_name},\n\n"
            "bitte bestätige deine neue E-Mail-Adresse für {event_name}:\n"
            "{verification_url}\n\n"
            "Die Änderung deiner Adresse hat keinen Einfluss auf deine Teilnahme "
            "oder deine Schichtzuteilungen."
            "\n\nDein Veranstaltungsteam"
        ),
        delivery_mode=AUTOMATIC,
    ),
    TemplateDefinition(
        key="edit_link_recovery",
        name="Verwaltungslink erneut anfordern",
        trigger_description="Auf Anforderung über die Veranstaltungsseite.",
        subject="Verwaltungslink für {event_name} angefordert",
        body=(
            "Hallo {first_name},\n\nhier kannst du innerhalb von 30 Minuten "
            "einen neuen Verwaltungslink aktivieren:\n{edit_url}\n\n"
            "Falls du keinen Link angefordert hast, kannst du diese E-Mail ignorieren. "
            "Dein bisheriger Link funktioniert weiterhin, bis du den neuen aktivierst."
        ),
        delivery_mode=AUTOMATIC,
    ),
    TemplateDefinition(
        key="registration_updated",
        name="Anmeldung geändert",
        trigger_description="Nach einer Änderung von Kontaktdaten oder Schichten.",
        subject="Deine Anmeldung für {event_name} wurde aktualisiert",
        body=(
            "Hallo {first_name},\n\n"
            "deine Kontaktdaten oder Schichten für {event_name} wurden "
            "aktualisiert.\n\nDein Veranstaltungsteam"
        ),
        delivery_mode=MANUAL,
    ),
    TemplateDefinition(
        key="registration_cancellation",
        name="Schicht storniert",
        trigger_description="Wenn eine ehrenamtliche Person eine Schicht storniert.",
        subject="Schicht bei {event_name} storniert",
        body=(
            "Hallo {first_name},\n\n"
            "deine Schicht „{shift_title}“ bei {event_name} wurde storniert."
            "\n\nDein Veranstaltungsteam"
        ),
        delivery_mode=MANUAL,
    ),
    TemplateDefinition(
        key="guardian_consent",
        name="Einwilligung für Minderjährige anfordern",
        trigger_description=(
            "Nach Bestätigung der Anmeldeadresse oder wenn das "
            "Organisationsteam eine minderjährige Person anlegt."
        ),
        subject="Einwilligung für deine Teilnahme an {event_name}",
        body=(
            "Hallo {first_name},\n\nfür deinen Check-in bei {event_name} brauchen "
            "wir die unterschriebene Einwilligung einer erziehungsberechtigten "
            "Person. Bitte schickt das Dokument als PDF per E-Mail an das "
            "Veranstaltungsteam. Kontakt: {contact_email}."
            "\n\nWir prüfen das Dokument vor deinem Check-in."
        ),
        delivery_mode=AUTOMATIC,
    ),
    TemplateDefinition(
        key=PARTICIPATION_CONFIRMED,
        name="Teilnahme fix bestätigt",
        trigger_description=(
            "Wenn das Organisationsteam die Teilnahme ausdrücklich bestätigt."
        ),
        subject="Deine Teilnahme an {event_name} ist fix bestätigt",
        body=(
            "Hallo {first_name},\n\ndeine Teilnahme an {event_name} ist fix bestätigt. "
            "Deine Schichtzuteilungen und Wartelistenplätze bleiben bestehen. "
            "Danke, dass du dabei bist!\n\nDein Veranstaltungsteam"
        ),
        delivery_mode=AUTOMATIC,
    ),
    TemplateDefinition(
        key="registration_rejected",
        name="Anmeldung abgelehnt",
        trigger_description=(
            "Wenn die Administration eine Person ablehnt; aktive Zuteilungen "
            "werden gleichzeitig aufgehoben."
        ),
        subject="Rückmeldung zu deiner Anmeldung für {event_name}",
        body=(
            "Hallo {first_name},\n\n"
            "leider können wir deine Anmeldung für {event_name} nicht annehmen.\n"
            "Begründung: {reason}\n\nBei Rückfragen: {contact_email}\n\n"
            "Dein Veranstaltungsteam"
        ),
        delivery_mode=AUTOMATIC,
    ),
    TemplateDefinition(
        key="waitlist_promoted",
        name="Von Warteliste nachgerückt",
        trigger_description=(
            "Wenn die Administration die erste wartende Person auf einen freien "
            "Schichtplatz nachrücken lässt."
        ),
        subject="Freier Platz bei {event_name}",
        body=(
            "Hallo {first_name},\n\n"
            "für die Schicht „{shift_title}“ bei {event_name} ist ein Platz für dich "
            "frei geworden. Deine Schichtzuteilung wurde aktualisiert.\n\n"
            "Dein Veranstaltungsteam"
        ),
        delivery_mode=AUTOMATIC,
    ),
)


def ensure_mail_templates(db: Session) -> list[MailTemplate]:
    templates = {item.key: item for item in db.scalars(select(MailTemplate))}
    missing = [
        {
            "key": item.key,
            "name": item.name,
            "trigger_description": item.trigger_description,
            "subject_template": item.subject,
            "body_template": item.body,
            "delivery_mode": item.delivery_mode,
        }
        for item in DEFAULT_TEMPLATES
        if item.key not in templates
    ]
    if missing:
        insert = sqlite_insert if db.get_bind().dialect.name == "sqlite" else pg_insert
        # Another session may have inserted or edited a default since our read.
        db.execute(
            insert(MailTemplate)
            .values(missing)
            .on_conflict_do_nothing(index_elements=["key"])
        )
        rows = db.scalars(
            select(MailTemplate).where(
                MailTemplate.key.in_([item["key"] for item in missing])
            )
        )
        templates.update((row.key, row) for row in rows)
    return [templates[item.key] for item in DEFAULT_TEMPLATES]


def get_mail_template(db: Session, key: str) -> MailTemplate | None:
    ensure_mail_templates(db)
    return db.scalar(select(MailTemplate).where(MailTemplate.key == key))


def unknown_placeholders(value: str) -> set[str]:
    return set(PLACEHOLDER_PATTERN.findall(value)) - ALLOWED_PLACEHOLDERS


def queue_templated_mail(
    db: Session,
    volunteer: Volunteer,
    key: str,
    context: dict[str, str] | None = None,
) -> OutboxMessage | None:
    template = get_mail_template(db, key)
    if template is None or template.delivery_mode == DISABLED:
        return None
    return queue_mail_from_template(db, volunteer, template, context)


def queue_mail_from_template(
    db: Session,
    volunteer: Volunteer,
    template: MailTemplate,
    context: dict[str, str] | None = None,
) -> OutboxMessage:
    key = template.key
    values = {
        "first_name": volunteer.first_name,
        "last_name": volunteer.last_name,
        "event_name": volunteer.event.name,
        "contact_email": volunteer.event.contact_email or "nicht hinterlegt",
        **(context or {}),
    }
    body, html_body = render_mail_body(db, template.body_template, values)
    subject = render_template(template.subject_template, values).replace("\n", " ")
    if key == BRIEFING_PUBLISHED:
        # A long briefing title can fill the subject after placeholder expansion.
        subject = " ".join(subject.splitlines())[:255]
    message = OutboxMessage(
        volunteer_id=volunteer.id,
        kind=key,
        subject=subject,
        body=body,
        html_body=html_body,
        blank_guardian_form=(
            template.blank_guardian_form if key == "guardian_consent" else None
        ),
        recipient_email=volunteer.email,
        delivery_mode=template.delivery_mode,
    )
    db.add(message)
    return message


def disable_pending_participation_mail(
    db: Session, volunteer_id: int, reason: str
) -> None:
    db.execute(
        update(OutboxMessage)
        .where(
            OutboxMessage.volunteer_id == volunteer_id,
            OutboxMessage.kind == PARTICIPATION_CONFIRMED,
            OutboxMessage.sent_at.is_(None),
            OutboxMessage.attempted_at.is_(None),
            OutboxMessage.delivery_mode.in_([MANUAL, AUTOMATIC]),
        )
        .values(delivery_mode=DISABLED, last_error=reason)
    )
