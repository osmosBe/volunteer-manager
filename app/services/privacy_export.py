"""Build a reviewable, per-person copy without disclosing access links or secrets."""

import json
import re
from dataclasses import dataclass
from datetime import date
from enum import Enum

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.models import (
    AgeGroup,
    AuditLog,
    Block,
    BriefingConfirmation,
    Event,
    EventInvitation,
    OutboxMessage,
    Volunteer,
)
from app.models.future_contact import FutureContact
from app.services.email_addresses import validate_email_address
from app.services.volunteers import deterministic_email_hash, normalize_email

# Stored messages can contain live bearer links, including historical origins.
ACCESS_URL = re.compile(
    r"""(?:https?://|//|/(?:anmeldung|wiederkontakt|kontakt|admin)/)[^\s<>"']+""",
    re.IGNORECASE,
)
SECRET_KEY = re.compile(
    r"password|passwort|secret|token|credential|cookie|authorization|api[_-]?key|hash",
    re.IGNORECASE,
)
AUTH_HEADER = re.compile(r"\b(Bearer|Basic) [A-Za-z0-9_./+~=-]+", re.IGNORECASE)
MASK = "[entfernt]"


def clean_text(value: str) -> str:
    return AUTH_HEADER.sub(MASK, ACCESS_URL.sub(MASK, value))


def safe_json(value):
    if isinstance(value, dict):
        return {
            clean_text(key): safe_json(item)
            for key, item in value.items()
            if not SECRET_KEY.search(key)
        }
    if isinstance(value, list):
        return [safe_json(item) for item in value]
    if isinstance(value, str):
        return clean_text(value)
    return value


def readable_json(raw: str) -> str:
    try:
        value = safe_json(json.loads(raw))
    except ValueError:
        return MASK if SECRET_KEY.search(raw) else clean_text(raw)
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, indent=2)


@dataclass
class Candidate:
    key: str
    label: str
    record: Volunteer | Block | FutureContact | EventInvitation


def find_candidates(db: Session, addresses: str) -> dict[str, Candidate]:
    """Find exact matches for manual attribution."""
    emails = {
        validate_email_address(normalize_email(item))
        for item in addresses.splitlines()
        if item.strip()
    }
    if not emails or len(emails) > 20:
        raise ValueError("Bitte eine bis zwanzig bekannte Adressen eingeben.")
    candidates = {}
    volunteers = db.scalars(
        select(Volunteer)
        .where(Volunteer.email_normalized.in_(emails))
        .order_by(Volunteer.id)
    )
    for volunteer in volunteers:
        key = f"anmeldung-{volunteer.id}"
        candidates[key] = Candidate(
            key,
            f"Anmeldung {volunteer.id} · {volunteer.event.name} · "
            f"{volunteer.first_name} {volunteer.last_name} · {volunteer.email}",
            volunteer,
        )
    hashes = [deterministic_email_hash(email) for email in emails]
    blocks = db.scalars(
        select(Block).where(Block.email_hash.in_(hashes)).order_by(Block.id)
    )
    for block in blocks:
        key = f"sperre-{block.id}"
        candidates[key] = Candidate(
            key,
            f"Sperrvermerk {block.id} · "
            f"{block.first_name or ''} {block.last_name or ''}",
            block,
        )
    for contact in db.scalars(
        select(FutureContact)
        .where(FutureContact.email.in_(emails))
        .order_by(FutureContact.id)
    ):
        key = f"kontakt-{contact.id}"
        candidates[key] = Candidate(key, f"Wiederkontakt · {contact.email}", contact)
    for invite, event_name in db.execute(
        select(EventInvitation, Event.name)
        .join(Event, Event.id == EventInvitation.event_id)
        .where(EventInvitation.email_hash.in_(hashes))
        .order_by(EventInvitation.id)
    ):
        key = f"einladung-{invite.id}"
        candidates[key] = Candidate(key, f"Einladungsliste · {event_name}", invite)
    return candidates


def value_text(value) -> str:
    if isinstance(value, bool):
        return "Ja" if value else "Nein"
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Enum):
        return value.value
    return clean_text(str(value))


def section(title: str, **fields) -> str:
    values = [
        f"{label.replace('E_Mail', 'E-Mail').replace('_', ' ')}: {value_text(value)}"
        for label, value in fields.items()
        if value is not None and value != ""
    ]
    return "\n".join([clean_text(title), *values])


def message_section(message: OutboxMessage) -> str:
    return section(
        "Nachricht",
        Betreff=message.subject,
        Inhalt=message.body,
        Empfängeradresse=message.recipient_email,
        Anlass=message.kind,
        Erstellt=message.created_at,
        Versandmodus=message.delivery_mode,
        Versandversuch=message.attempted_at,
        Versandweg=message.attempted_via,
        Versandzeitpunkt=message.sent_at,
    )


def registration_sections(db: Session, volunteer: Volunteer) -> list[str]:
    parts = [
        section(
            f"Anmeldung {volunteer.id} · {volunteer.event.name}",
            Vorname=volunteer.first_name,
            Nachname=volunteer.last_name,
            Pronomen=volunteer.pronouns,
            E_Mail=volunteer.email,
            Telefon=volunteer.phone,
            Geburtsdatum=volunteer.birth_date,
            Geburtsdatum_geprüft=volunteer.birth_date_verified,
            Altersgruppe=volunteer.age_group,
            Status=volunteer.status,
            Angelegt=volunteer.created_at,
            Geändert=volunteer.updated_at,
            Notfallkontakt=volunteer.emergency_contact_name,
            Notfalltelefon=volunteer.emergency_contact_phone,
            Shirtgröße=volunteer.tshirt_size,
            Verpflegung=volunteer.food_choice,
            Ernährungsbedarf=volunteer.dietary_needs,
            Unterstützungsbedarf=volunteer.accessibility_needs,
            Erfahrung=volunteer.experience,
            Anmerkungen=volunteer.notes,
            Interne_Notiz=volunteer.internal_note,
            Eventkontakt_erlaubt=volunteer.contact_consent,
            Wiederkontakt_erlaubt=volunteer.future_contact_consent,
            Wiederkontakt_Einwilligung_am=volunteer.future_contact_consented_at,
            Wiederkontakt_Einwilligungstext=volunteer.future_contact_text,
            Einwilligungszeitpunkt=volunteer.consented_at,
            Datenschutzhinweis_Version=volunteer.privacy_version,
            E_Mail_bestätigt=volunteer.email_verified_at,
            Teilnahmestatus=(
                None if volunteer.anonymized_at else volunteer.participation_label
            ),
            Anmeldung_erfasst_über={
                "public": "Öffentliches Anmeldeformular",
                "admin": "Verwaltung",
            }.get(volunteer.participation_source, volunteer.participation_source),
            Teilnahme_angefragt_am=volunteer.participation_requested_at,
            Teilnahme_manuell_bestätigt_am=volunteer.participation_confirmed_at,
            Bestätigungsmail_versandt=volunteer.email_verification_sent_at,
            Verwaltungslink_angefordert=volunteer.edit_recovery_requested_at,
            Verwaltungslink_widerrufen=volunteer.edit_token_revoked_at,
            Anonymisiert=volunteer.anonymized_at,
        )
    ]
    if volunteer.age_group != AgeGroup.adult or volunteer.guardian_has_document:
        parts.append(
            section(
                "Einwilligung der erziehungsberechtigten Person",
                Dokument_abgelegt=volunteer.guardian_has_document,
                Manuell_freigegeben_am=volunteer.guardian_approved_at,
            )
        )
    parts.extend(
        section(
            "Zusatzfeld", Feld=field.field_id, Inhalt=readable_json(field.value_json)
        )
        for field in volunteer.custom_fields
        if not SECRET_KEY.search(field.field_id)
    )
    related = {
        "volunteer": [str(volunteer.id)],
        "shift_assignment": [],
        "outbox_message": [],
    }
    for assignment in volunteer.assignments:
        related["shift_assignment"].append(str(assignment.id))
        parts.append(
            section(
                f"Schicht · {assignment.shift.title}",
                Von=assignment.shift.starts_at,
                Bis=assignment.shift.ends_at,
                Aufgabe=assignment.shift.role.name if assignment.shift.role else None,
                Status=assignment.assignment_status,
                Herkunft=assignment.source,
                Eignung=assignment.eligibility_status,
                Angemeldet=assignment.registered_at,
                Bestätigt=assignment.confirmed_at,
                Storniert=assignment.cancelled_at,
                Eingecheckt=assignment.checked_in_at,
                Interne_Notiz=assignment.internal_note,
            )
        )
        checkin = assignment.checkin
        if checkin:
            parts.append(
                section(
                    "Check-in",
                    Ankunft=checkin.checked_in_at,
                    Abgang=checkin.checked_out_at,
                    Schlüsselband=checkin.lanyard_issued,
                    Armband=checkin.wristband_issued,
                    Funkgerät=checkin.radio_issued,
                    Goodiebag=checkin.goodiebag_received,
                    Sonstige_Ausgabe=checkin.other_issued,
                    Materialrückgabe=checkin.materials_returned_at,
                    Notiz=checkin.note,
                )
            )
            for item in checkin.material_issues:
                parts.append(
                    section(
                        "Material",
                        Bezeichnung=item.material.name,
                        Menge=item.quantity_issued,
                        Rückgabe_erforderlich=item.return_required,
                        Ausgegeben=item.issued_at,
                        Zurückgegeben=item.returned_at,
                    )
                )
    for item in db.scalars(
        select(BriefingConfirmation).where(
            BriefingConfirmation.volunteer_id == volunteer.id
        )
    ):
        parts.append(
            section(
                "Briefing",
                Titel=item.briefing.title,
                Version=item.briefing.version,
                Bestätigt=item.confirmed_at,
            )
        )
    for item in volunteer.files:
        parts.append(
            section(
                "Datei",
                Dateiname=item.original_filename,
                Typ=item.file_type,
                Format=item.mime_type,
                Größe_in_Bytes=item.size_bytes,
                Hochgeladen=item.uploaded_at,
                Fällig=item.expires_at,
            )
        )
    for message in db.scalars(
        select(OutboxMessage)
        .where(OutboxMessage.volunteer_id == volunteer.id)
        .order_by(OutboxMessage.id)
    ):
        related["outbox_message"].append(str(message.id))
        parts.append(message_section(message))
    parts.extend(audit_sections(db, related))
    return parts


def audit_sections(db, related):
    parts = []
    matches = [
        (AuditLog.entity_type == kind) & AuditLog.entity_id.in_(ids)
        for kind, ids in related.items()
        if ids
    ]
    for log in db.scalars(select(AuditLog).where(or_(*matches)).order_by(AuditLog.id)):
        parts.append(
            section(
                "Protokolleintrag",
                Zeitpunkt=log.created_at,
                Vorgang=log.action,
                Änderungen=(
                    readable_json(log.metadata_json) if log.metadata_json else None
                ),
            )
        )
    return parts


def render_copy(
    db: Session, candidates: dict[str, Candidate], selected: list[str]
) -> str:
    if not selected or not set(selected).issubset(candidates):
        raise ValueError("Bitte die zugeordneten Treffer erneut auswählen.")
    parts = ["Personenbezogene Auskunft"]
    for key in dict.fromkeys(selected):
        record = candidates[key].record
        if isinstance(record, Volunteer):
            parts.extend(registration_sections(db, record))
        elif isinstance(record, EventInvitation):
            event = db.get(Event, record.event_id)
            parts.append(
                section(
                    "Veranstaltungsbezogene Einladungsliste",
                    Veranstaltung=event.name if event else None,
                    E_Mail=record.email,
                    Vorname=record.first_name,
                    Nachname=record.last_name,
                    Herkunft=record.source,
                    Erfasst=record.created_at,
                    Ausschluss_am=record.opted_out_at,
                )
            )
        elif isinstance(record, FutureContact):
            parts.append(
                section(
                    "Wiederkontakt für weitere Einsätze",
                    E_Mail=record.email,
                    Anrede_oder_Pronomen=record.pronouns,
                    Einwilligungsnachweis=record.consent_text,
                    Bestätigt=record.consented_at,
                    Aktiv_verlängert=record.renewed,
                    Erinnerungsmail_eingereiht=record.reminded_at,
                )
            )
            messages = db.scalars(
                select(OutboxMessage)
                .where(OutboxMessage.future_contact_id == record.id)
                .order_by(OutboxMessage.id)
            ).all()
            parts.extend(message_section(message) for message in messages)
            parts.extend(
                audit_sections(
                    db,
                    {
                        "future_contact": [str(record.id)],
                        "outbox_message": [str(message.id) for message in messages],
                    },
                )
            )
        else:
            parts.append(
                section(
                    "Sperrvermerk",
                    Vorname=record.first_name,
                    Nachname=record.last_name,
                    Geburtsdatum=record.birth_date,
                    Kategorie=record.block_category,
                    Status=record.block_status,
                    Erfasst=record.created_at,
                    Prüfung=record.review_at,
                    Ablauf=record.expires_at,
                )
            )
    return "\n\n".join(parts)
