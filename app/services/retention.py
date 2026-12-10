"""Plan and apply exactly the deletion scope shown to the operator."""

import hashlib
import json
from dataclasses import dataclass, field
from datetime import timedelta

from sqlalchemy import delete, or_, select
from sqlalchemy.orm import Session

from app.database.session import reserve_sqlite_writer
from app.models import (
    AuditLog,
    Block,
    Briefing,
    BriefingConfirmation,
    CheckIn,
    CheckInMaterial,
    Event,
    EventInvitation,
    EventInvitationManager,
    EventStatus,
    FileRecord,
    FutureContact,
    OutboxMessage,
    Role,
    Shift,
    ShiftAssignment,
    Team,
    TeamMaterial,
    Volunteer,
    VolunteerCustomField,
)
from app.models.core import BriefingPublication, RetentionPolicy, utcnow
from app.services.email_addresses import validate_email_address
from app.services.future_contacts import (
    contact_policy,
    contact_source_changes,
    reassign_contact_sources,
)
from app.services.volunteers import deterministic_email_hash, normalize_email

RULES = {
    "events": "Archivierte Veranstaltungen",
    "outbox": "Versendete Mails",
    "audit": "Audit-Einträge",
}
MODES = {"off": "Aus", "confirm": "Nach Bestätigung", "automatic": "Automatisch"}
LABELS = {
    "events": "Veranstaltungen",
    "volunteers": "Anmeldungen",
    "event_invitation_managers": "Berechtigungen für Einladungen",
    "event_invitation_recipients": "Einladungsliste und Sperrvermerke",
    "teams": "Bereiche",
    "roles": "Rollen",
    "shifts": "Schichten",
    "shift_assignments": "Zuteilungen",
    "checkins": "Check-ins",
    "checkin_materials": "Materialausgaben",
    "team_materials": "Bereichsmaterialien",
    "briefings": "Briefings",
    "briefing_publications": "Briefing-Veröffentlichungen",
    "briefing_confirmations": "Briefingbestätigungen",
    "volunteer_custom_fields": "Zusatzfelder",
    "file_records": "Dateien",
    "outbox_messages": "Mails",
    "blocks": "Sperren",
    "audit_logs": "Protokolleinträge",
    "future_contacts": "Wiederkontakte",
    "guardian_consents": "Einwilligungen Erziehungsberechtigter",
}
BATCH_SIZE = 50


class RetentionError(ValueError):
    pass


@dataclass
class Scope:
    kind: str
    target: str
    # Per request or transaction. The audit stores only counts.
    ids: dict[str, list[int | str]] = field(default_factory=dict)
    versions: dict[str, list[tuple]] = field(default_factory=dict)
    details: list[str] = field(default_factory=list)
    blockers: list[str] = field(default_factory=list)
    policy: tuple = ()
    review_delivery: bool = False
    review_files: bool = False

    @property
    def digest(self):
        payload = [
            self.kind,
            self.target,
            self.policy,
            self.ids,
            self.versions,
            self.blockers,
        ]
        return hashlib.sha256(
            json.dumps(payload, sort_keys=True, default=str).encode()
        ).hexdigest()

    @property
    def counts(self):
        return {k: len(v) for k, v in self.ids.items() if v}


def _rows(db, scope, model, where, *extra, lock=False, limit=None, id_column=None):
    identifier = model.id if id_column is None else id_column
    columns = [identifier]
    for name in ("created_at", "updated_at"):
        if hasattr(model, name):
            columns.append(getattr(model, name))
    query = select(*columns, *extra).where(where).order_by(identifier)
    if limit is not None:
        query = query.limit(limit)
    if lock:
        query = query.with_for_update()
    rows = db.execute(query).all()
    key = model.__tablename__
    scope.ids[key] = [r[0] for r in rows]
    scope.versions[key] = [tuple(r) for r in rows]
    return scope.ids[key]


def _mail_rows(db, scope, where, lock, limit=None):
    _rows(
        db,
        scope,
        OutboxMessage,
        where,
        OutboxMessage.sent_at,
        OutboxMessage.attempted_at,
        OutboxMessage.last_error,
        OutboxMessage.recipient_email,
        OutboxMessage.subject,
        lock=lock,
        limit=limit,
    )
    for row in scope.versions["outbox_messages"]:
        mail_id, _, sent, attempt, error, recipient, subject = row
        if not sent and attempt and error and scope.kind == "message":
            # The worker recorded the provider error after its attempt. Managers
            # can remove this one row only after checking the actual outcome.
            scope.review_delivery = True
        elif not sent and attempt:
            scope.blockers.append(
                f"Mail #{mail_id}: Übergabe läuft oder Zustellung ist ungeklärt."
            )
        if scope.kind == "message":
            scope.details.append(
                f"Mail #{mail_id} · {subject} · {recipient or 'Anmeldeadresse'}"
            )
        if scope.kind == "rule" and scope.target == "outbox" and sent:
            scope.details.append(
                f"Mail #{mail_id} · versendet am {sent:%d.%m.%Y %H:%M} UTC"
            )


def _audits(db, scope, lock):
    entities = {
        "volunteers": "volunteer",
        "shift_assignments": "shift_assignment",
        "events": "event",
        "shifts": "shift",
        "teams": "team",
        "team_materials": "team_material",
        "roles": "role",
        "briefings": "briefing",
        "outbox_messages": "outbox_message",
    }
    conditions = [
        (AuditLog.entity_type == entity)
        & AuditLog.entity_id.in_([str(i) for i in scope.ids[key]])
        for key, entity in entities.items()
        if scope.ids.get(key)
    ]
    if conditions:
        _rows(db, scope, AuditLog, or_(*conditions), lock=lock)


def _registration_scope(db, scope, volunteer_filter, lock):
    volunteers = _rows(
        db, scope, Volunteer, volunteer_filter, Volunteer.email_normalized, lock=lock
    )
    if volunteers:
        names = db.execute(
            select(Volunteer.id, Volunteer.first_name, Volunteer.last_name, Event.name)
            .join(Event)
            .where(Volunteer.id.in_(volunteers))
            .order_by(Volunteer.id)
        )
        scope.details.extend(
            f"Anmeldung #{i} · {first} {last} · {event}"
            for i, first, last, event in names
        )
    assignment_ids = _rows(
        db,
        scope,
        ShiftAssignment,
        ShiftAssignment.volunteer_id.in_(volunteers),
        lock=lock,
    )
    checkin_ids = _rows(
        db, scope, CheckIn, CheckIn.assignment_id.in_(assignment_ids), lock=lock
    )
    _rows(
        db,
        scope,
        CheckInMaterial,
        CheckInMaterial.checkin_id.in_(checkin_ids),
        CheckInMaterial.returned_at,
        lock=lock,
    )
    _rows(
        db,
        scope,
        VolunteerCustomField,
        VolunteerCustomField.volunteer_id.in_(volunteers),
        lock=lock,
    )
    _rows(
        db,
        scope,
        BriefingConfirmation,
        BriefingConfirmation.volunteer_id.in_(volunteers),
        lock=lock,
    )
    files = _rows(
        db,
        scope,
        FileRecord,
        FileRecord.volunteer_id.in_(volunteers),
        FileRecord.uploaded_at,
        lock=lock,
    )
    if files:
        # Legacy metadata can address storage outside the application's authority.
        scope.review_files = True
        scope.details.extend(f"Externer Dateiverweis #{item}" for item in files)
    documents = db.execute(
        select(
            Volunteer.id,
            Volunteer.guardian_document_digest,
            Volunteer.guardian_approved_at,
        )
        .where(Volunteer.id.in_(volunteers), Volunteer.guardian_has_document)
        .order_by(Volunteer.id)
    ).all()
    scope.ids["guardian_consents"] = [row.id for row in documents]
    scope.versions["guardian_consents"] = [tuple(row) for row in documents]

    # A renewed consent is independent of its original event. When another
    # verified registration still supplies consent, move the proof before deletion.
    lost_sources = []
    moves = []
    for contact, alternative in contact_source_changes(db, volunteers):
        if alternative is None:
            lost_sources.append(contact.id)
        else:
            replacement = db.get(Volunteer, alternative)
            moves.append(
                (contact.id, alternative, replacement.updated_at, contact.consented_at)
            )
            scope.details.append(
                f"Wiederkontakt bleibt über Anmeldung #{alternative} erhalten."
            )
    scope.versions["contact_reassignments"] = moves
    contact_filter = FutureContact.id.in_(lost_sources)
    if scope.kind == "person":
        contact_filter = or_(contact_filter, FutureContact.email == scope.target)
    contacts = _rows(
        db,
        scope,
        FutureContact,
        contact_filter,
        FutureContact.consented_at,
        FutureContact.source_volunteer_id,
        FutureContact.renewed,
        lock=lock,
    )
    _mail_rows(
        db,
        scope,
        or_(
            OutboxMessage.volunteer_id.in_(volunteers),
            OutboxMessage.future_contact_id.in_(contacts),
        ),
        lock,
    )


def _event_scope(db, scope, where, lock, limit=None):
    if lock:
        # Rule execution takes the retention-policy row first, then the contact
        # policy, then event and registration rows. Manual requests use this order too.
        contact_policy(db, lock=True)
    events = _rows(
        db, scope, Event, where, Event.status, Event.archived_at, lock=lock, limit=limit
    )
    if not events:
        return
    if db.scalar(
        select(Event.id)
        .where(Event.id.in_(events), Event.status != EventStatus.archived)
        .limit(1)
    ):
        raise RetentionError(
            "Nur archivierte Veranstaltungen können endgültig gelöscht werden."
        )
    scope.details.extend(
        db.scalars(select(Event.name).where(Event.id.in_(events)).order_by(Event.id))
    )
    _rows(
        db,
        scope,
        EventInvitation,
        EventInvitation.event_id.in_(events),
        EventInvitation.opted_out_at,
        lock=lock,
    )
    _rows(
        db,
        scope,
        EventInvitationManager,
        EventInvitationManager.event_id.in_(events),
        lock=lock,
    )
    teams = _rows(db, scope, Team, Team.event_id.in_(events), lock=lock)
    _rows(db, scope, TeamMaterial, TeamMaterial.team_id.in_(teams), lock=lock)
    _rows(db, scope, Role, Role.team_id.in_(teams), lock=lock)
    shifts = _rows(db, scope, Shift, Shift.event_id.in_(events), lock=lock)
    briefs = _rows(db, scope, Briefing, Briefing.event_id.in_(events), lock=lock)
    _rows(
        db,
        scope,
        BriefingPublication,
        BriefingPublication.briefing_id.in_(briefs),
        lock=lock,
        id_column=BriefingPublication.key,
    )
    _registration_scope(db, scope, Volunteer.event_id.in_(events), lock)
    volunteers = scope.ids["volunteers"]
    cross_event = db.scalar(
        select(ShiftAssignment.id)
        .where(
            ShiftAssignment.shift_id.in_(shifts),
            ShiftAssignment.volunteer_id.not_in(volunteers),
        )
        .limit(1)
    )
    cross_brief = db.scalar(
        select(BriefingConfirmation.id)
        .where(
            BriefingConfirmation.briefing_id.in_(briefs),
            BriefingConfirmation.volunteer_id.not_in(volunteers),
        )
        .limit(1)
    )
    external_role = db.scalar(
        select(Shift.id)
        .where(Shift.role_id.in_(scope.ids["roles"]), Shift.event_id.not_in(events))
        .limit(1)
    )
    external_brief = db.scalar(
        select(Briefing.id)
        .where(
            Briefing.event_id.not_in(events),
            or_(Briefing.team_id.in_(teams), Briefing.role_id.in_(scope.ids["roles"])),
        )
        .limit(1)
    )
    external_material = db.scalar(
        select(CheckInMaterial.id)
        .where(
            CheckInMaterial.material_id.in_(scope.ids["team_materials"]),
            CheckInMaterial.checkin_id.not_in(scope.ids["checkins"]),
        )
        .limit(1)
    )
    if (
        cross_event
        or cross_brief
        or external_role
        or external_brief
        or external_material
    ):
        scope.blockers.append("Veranstaltungsübergreifende Zuordnungen zuerst klären.")


def archived_by(cutoff):
    return (Event.status == EventStatus.archived) & (Event.archived_at <= cutoff)


def deletion_scope(
    db: Session,
    kind: str,
    target: str,
    *,
    lock=False,
    now=None,
    proposed_policy=None,
    due_event_id=None,
) -> Scope:
    if lock:
        reserve_sqlite_writer(db)
        if kind in {"person", "registration"}:
            # Serialize with withdrawals, recipient selection and provider handoff.
            # All writers take the contact-policy lock before registration locks.
            contact_policy(db, lock=True)
    scope = Scope(kind, target)
    if kind == "rule":
        if target not in RULES:
            raise RetentionError("Unbekannte Löschregel.")
        query = select(RetentionPolicy).where(RetentionPolicy.kind == target)
        saved = db.scalar(query.with_for_update() if lock else query)
        rule = proposed_policy or saved
        if not rule:
            raise RetentionError("Zuerst die Löschregel konfigurieren.")
        scope.policy = (rule.days, rule.mode, rule.recipient)
        if proposed_policy is not None:
            scope.policy += (
                (saved.days, saved.mode, saved.recipient) if saved else (),
            )
        cutoff = (now or utcnow()) - timedelta(days=rule.days)
        if target == "events":
            event_filter = archived_by(cutoff)
            if due_event_id is not None:
                event_filter &= Event.id == due_event_id
            _event_scope(
                db,
                scope,
                event_filter,
                lock,
                BATCH_SIZE,
            )
        elif target == "outbox":
            _mail_rows(db, scope, OutboxMessage.sent_at <= cutoff, lock, BATCH_SIZE)
        else:
            _rows(
                db,
                scope,
                AuditLog,
                AuditLog.created_at <= cutoff,
                lock=lock,
                limit=BATCH_SIZE,
            )
    elif kind == "person":
        email = validate_email_address(normalize_email(target))
        scope.target = email
        _registration_scope(db, scope, Volunteer.email_normalized == email, lock)
        _rows(
            db,
            scope,
            EventInvitation,
            EventInvitation.email_hash == deterministic_email_hash(email),
            EventInvitation.opted_out_at,
            lock=lock,
        )

        _rows(
            db,
            scope,
            Block,
            Block.email_hash == deterministic_email_hash(email),
            lock=lock,
        )
    else:
        if not target.isascii() or not target.isdigit() or not 0 < int(target) < 2**31:
            raise RetentionError("Ungültige Auswahl.")
        ident = int(target)
        if kind == "event":
            _event_scope(db, scope, Event.id == ident, lock)
        elif kind == "registration":
            _registration_scope(db, scope, Volunteer.id == ident, lock)
        elif kind == "message":
            _mail_rows(db, scope, OutboxMessage.id == ident, lock)
        else:
            raise RetentionError("Unbekannte Auswahl.")
    if kind != "rule" or target != "audit":
        _audits(db, scope, lock)
    return scope


def apply_scope(
    db, scope, *, actor, delivery_reviewed=False, external_files_removed=False
):
    """Call only with a fresh locked scope in the current transaction."""
    if scope.blockers:
        raise RetentionError(
            "Vor der Löschung zuerst die offenen Punkte in der Vorschau klären."
        )
    if scope.review_delivery and not delivery_reviewed:
        raise RetentionError(
            "Bitte zuerst das Zustellergebnis beim Versanddienst klären."
        )
    if scope.review_files and not external_files_removed:
        raise RetentionError("Bitte die Löschung externer Dateien zuerst prüfen.")
    if not scope.counts:
        return
    # Delete roots using the database's ON DELETE CASCADE; do not make SQLAlchemy
    # clear non-null FKs or load file bytes. Audit records have no physical FK.
    if scope.ids.get("volunteers"):
        reassign_contact_sources(db, scope.ids["volunteers"])
    for model in (
        AuditLog,
        Block,
        OutboxMessage,
        FutureContact,
        EventInvitation,
        Volunteer,
        Event,
    ):
        ids = scope.ids.get(model.__tablename__)
        if ids:
            db.execute(
                delete(model)
                .where(model.id.in_(ids))
                .execution_options(synchronize_session=False)
            )
    record_deletion(
        db, scope.target if scope.kind == "rule" else scope.kind, scope.counts, actor
    )
    db.flush()


def record_deletion(db, rule: str, counts: dict[str, int], actor: str):
    if actor not in {"admin", "manager", "automatic"}:
        raise ValueError(
            "Für das Löschprotokoll ist eine Rollenbezeichnung erforderlich."
        )
    db.add(
        AuditLog(
            action="privacy.deleted",
            entity_type="retention",
            actor_user_id=actor,
            metadata_json=json.dumps({"rule": rule, "counts": counts}, sort_keys=True),
        )
    )


def confirm_deletion(
    db,
    kind,
    target,
    digest,
    *,
    actor,
    now=None,
    delivery_reviewed=False,
    external_files_removed=False,
):
    scope = deletion_scope(db, kind, target, lock=True, now=now)
    if scope.digest != digest:
        raise RetentionError(
            "Der Löschumfang hat sich geändert. Bitte eine neue Vorschau prüfen."
        )
    if kind == "rule" and scope.policy[1] == "off":
        raise RetentionError("Diese Löschregel ist deaktiviert.")
    apply_scope(
        db,
        scope,
        actor=actor,
        delivery_reviewed=delivery_reviewed,
        external_files_removed=external_files_removed,
    )
    return scope
