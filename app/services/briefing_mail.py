"""Explicit, event-scoped briefing publication and its immutable mail batch."""

from collections import defaultdict
from uuid import uuid4

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session, selectinload

from app.models import (
    AssignmentStatus,
    Briefing,
    Event,
    OutboxMessage,
    Role,
    Shift,
    ShiftAssignment,
    Volunteer,
)
from app.models.core import (
    INACTIVE_PARTICIPATION_EVENTS,
    BriefingPublication,
    EligibilityStatus,
    ShiftStatus,
    utcnow,
)
from app.services.admin import AdminWorkflowError, record_audit
from app.services.future_contacts import as_utc, contact_policy
from app.services.mail_templates import (
    AUTOMATIC,
    BRIEFING_PUBLISHED,
    DISABLED,
    get_mail_template,
    queue_mail_from_template,
)


def ready_for_publication(briefing: Briefing) -> bool:
    visible = briefing.visible_from
    return briefing.event.status not in INACTIVE_PARTICIPATION_EVENTS and (
        visible is None or as_utc(visible) <= utcnow()
    )


def matches_audience(briefing: Briefing, person: Volunteer) -> bool:
    if (
        person.event_id != briefing.event_id
        or not person.contact_consent
        or person.participation_confirmed_at is None
        or not person.participation_current
        or (
            person.participation_requires_verified_email
            and person.email_verified_at is None
        )
    ):
        return False
    if briefing.team_id is None and briefing.role_id is None:
        return True
    for assignment in person.assignments:
        shift = assignment.shift
        role = shift.role
        if (
            assignment.assignment_status
            in (AssignmentStatus.confirmed, AssignmentStatus.checked_in)
            and assignment.eligibility_status == EligibilityStatus.eligible
            and shift.event_id == briefing.event_id
            and shift.status not in (ShiftStatus.cancelled, ShiftStatus.completed)
            and role is not None
            and role.team.event_id == briefing.event_id
            and (briefing.role_id is None or role.id == briefing.role_id)
            and (briefing.team_id is None or role.team_id == briefing.team_id)
        ):
            return True
    return False


def eligible_people(db: Session, event_id: int) -> list[Volunteer]:
    return list(
        db.scalars(
            select(Volunteer)
            .where(
                Volunteer.event_id == event_id,
                Volunteer.participation_confirmed_at.is_not(None),
                Volunteer.contact_consent.is_(True),
                Volunteer.anonymized_at.is_(None),
            )
            .options(
                selectinload(Volunteer.assignments)
                .selectinload(ShiftAssignment.shift)
                .selectinload(Shift.role)
                .selectinload(Role.team)
            )
            .execution_options(populate_existing=True)
            .order_by(Volunteer.id)
        )
    )


def recipients(briefing: Briefing, people: list[Volunteer]) -> list[Volunteer]:
    result = {}
    for person in people:
        if matches_audience(briefing, person):
            result.setdefault(person.email_normalized, person)
    return list(result.values())


def publish_briefing(
    db: Session, event_id: int, briefing_id: int, version: str, actor: str
) -> str | None:
    # Privacy erasure and address changes take the same lock first. A completed
    # anonymisation must never be followed by a stale recipient snapshot.
    contact_policy(db, lock=True)
    event = db.scalar(
        select(Event)
        .where(Event.id == event_id)
        .with_for_update(read=True)
        .execution_options(populate_existing=True)
    )
    briefing = db.scalar(
        select(Briefing)
        .where(Briefing.id == briefing_id, Briefing.event_id == event_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if event is None or briefing is None:
        raise LookupError
    if version != briefing.version:
        raise AdminWorkflowError(
            "Die Briefingversion hat sich geändert. Bitte erneut prüfen."
        )
    if db.scalar(
        select(BriefingPublication.key).where(
            BriefingPublication.briefing_id == briefing_id,
            BriefingPublication.version == version,
        )
    ):
        return None
    if not ready_for_publication(briefing):
        raise AdminWorkflowError(
            "Diese Briefingversion kann derzeit nicht veröffentlicht werden."
        )
    template = get_mail_template(db, BRIEFING_PUBLISHED)
    mode = template.delivery_mode
    if mode == DISABLED:
        raise AdminWorkflowError(
            "Die Briefingvorlage ist deaktiviert. Der Entwurf bleibt erhalten."
        )
    audience = recipients(briefing, eligible_people(db, event_id))
    if not audience:
        raise AdminWorkflowError(
            "Keine berechtigten Empfänger:innen. Der Entwurf bleibt erhalten."
        )
    key = uuid4().hex
    db.add(
        BriefingPublication(
            key=key,
            briefing_id=briefing.id,
            version=version,
            delivery_mode=mode,
            queued_count=len(audience),
        )
    )
    context = {
        "briefing_title": briefing.title,
        "briefing_text": briefing.content,
        "briefing_version": version,
    }
    for person in audience:
        message = queue_mail_from_template(db, person, template, context)
        message.briefing_publication_key = key
    record_audit(
        db,
        action="briefing.published",
        entity_type="briefing",
        entity_id=briefing.id,
        actor=actor,
        changes={"version": version, "queued": len(audience), "mode": mode},
    )
    db.commit()
    return key if mode == AUTOMATIC else None


def process_briefing_outbox(db: Session, *, publication_key: str | None = None) -> int:
    from app.services.mail_delivery import (
        BATCH_LIMIT,
        deliver_automatic_ids,
        outbox_transport,
    )

    query = (
        select(OutboxMessage.id, BriefingPublication.key)
        .join(
            BriefingPublication,
            BriefingPublication.key == OutboxMessage.briefing_publication_key,
        )
        .where(
            OutboxMessage.kind == BRIEFING_PUBLISHED,
            BriefingPublication.delivery_mode == AUTOMATIC,
            OutboxMessage.delivery_mode == AUTOMATIC,
            OutboxMessage.sent_at.is_(None),
            OutboxMessage.attempted_at.is_(None),
            OutboxMessage.last_error.is_(None),
        )
        .order_by(OutboxMessage.id)
    )
    if publication_key is None:
        query = query.limit(BATCH_LIMIT)
    else:
        query = query.where(BriefingPublication.key == publication_key)
    batches = defaultdict(list)
    for ident, key in db.execute(query):
        batches[key].append(ident)
    transport = outbox_transport(db)
    return sum(
        deliver_automatic_ids(db, ids, transport, briefing_key=key)
        for key, ids in batches.items()
    )


def deliver_publication(bind, key: str) -> None:
    with Session(bind) as db:
        process_briefing_outbox(db, publication_key=key)


def briefing_page_data(db: Session, event: Event) -> dict:
    pubs = list(
        db.scalars(
            select(BriefingPublication)
            .join(Briefing)
            .where(Briefing.event_id == event.id)
        )
    )
    current = {(p.briefing_id, p.version): p for p in pubs}
    status = case(
        (OutboxMessage.sent_at.is_not(None), "übergeben"),
        (OutboxMessage.attempted_at.is_not(None), "Übergabe ungeklärt"),
        (OutboxMessage.delivery_mode == DISABLED, "gestoppt"),
        (OutboxMessage.last_error.is_not(None), "fehlgeschlagen"),
        else_="ausstehend",
    )
    counts = {p.key: {} for p in pubs}
    for key, label, amount in db.execute(
        select(OutboxMessage.briefing_publication_key, status, func.count())
        .where(OutboxMessage.briefing_publication_key.in_(counts))
        .group_by(OutboxMessage.briefing_publication_key, status)
    ):
        counts[key][label] = amount
    people = eligible_people(db, event.id)
    return {
        "publications": current,
        "delivery_counts": counts,
        "eligible_counts": {
            b.id: len(recipients(b, people))
            for b in event.briefings
            if (b.id, b.version) not in current
        },
        "ready": ready_for_publication,
        "briefing_mode": get_mail_template(db, BRIEFING_PUBLISHED).delivery_mode,
    }
