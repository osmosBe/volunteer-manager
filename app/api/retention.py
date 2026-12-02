"""Authenticated preview, confirmation and configuration of retention rules."""

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth.permissions import (
    has_permission,
    require_admin_access,
    require_permission,
)
from app.database.session import get_db, reserve_sqlite_writer
from app.models import Event, EventStatus
from app.models.core import RetentionPolicy, utcnow
from app.services.admin import record_audit
from app.services.email_addresses import validate_email_address
from app.services.event_archive import (
    archive_evidence,
    due_date,
    event_for_update,
    review_key,
)
from app.services.future_contacts import as_utc
from app.services.retention import (
    BATCH_SIZE,
    LABELS,
    MODES,
    RULES,
    confirm_deletion,
    deletion_scope,
)
from app.template_engine import templates

router = APIRouter()
BASE = "/admin/datenschutz"
manager = Depends(require_admin_access("manager"))
admin = Depends(require_permission("admin"))
database = Depends(get_db)


def page(request, template, **values):
    return templates.TemplateResponse(
        template,
        {
            "request": request,
            "base": BASE,
            "labels": LABELS,
            "rules": RULES,
            "modes": MODES,
            "batch_size": BATCH_SIZE,
            **values,
        },
        headers={"Cache-Control": "no-store"},
    )


@router.get(BASE, tags=["admin"])
def dashboard(request: Request, admin_user=manager, db: Session = database):
    policies = {r.kind: r for r in db.scalars(select(RetentionPolicy))}
    return page(
        request,
        "retention_dashboard.html",
        policies=policies,
        is_admin=has_permission(admin_user, "admin", db=db),
    )


def preview_page(db, request, kind, target, **values):
    try:
        scope = deletion_scope(
            db, kind, target, proposed_policy=values.get("proposed_policy")
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return page(request, "retention_preview.html", scope=scope, **values)


@router.get(BASE + "/vorschau/{kind}/{ident}", tags=["admin"])
def record_preview(
    kind: str, ident: int, request: Request, admin_user=manager, db: Session = database
):
    if kind not in {"event", "message", "registration"}:
        raise HTTPException(404)
    return preview_page(db, request, kind, str(ident))


@router.post(BASE + "/person", tags=["admin"])
def person_preview(
    request: Request, email: str = Form(), admin_user=manager, db: Session = database
):
    return preview_page(db, request, "person", email)


@router.get(BASE + "/regeln/{kind}", tags=["admin"])
def rule_preview(
    kind: str, request: Request, admin_user=manager, db: Session = database
):
    return preview_page(db, request, "rule", kind)


@router.post(BASE + "/bestaetigen", tags=["admin"])
def erase(
    request: Request,
    kind: str = Form(),
    target: str = Form(),
    digest: str = Form(),
    confirmed: bool = Form(False),
    delivery_reviewed: bool = Form(False),
    external_files_removed: bool = Form(False),
    admin_user=manager,
    db: Session = database,
):
    if not confirmed:
        raise HTTPException(
            422, "Bitte den angezeigten Löschumfang ausdrücklich bestätigen."
        )
    actor = "admin" if has_permission(admin_user, "admin", db=db) else "manager"
    try:
        scope = confirm_deletion(
            db,
            kind,
            target,
            digest,
            actor=actor,
            delivery_reviewed=delivery_reviewed,
            external_files_removed=external_files_removed,
        )
        db.commit()
    except ValueError as exc:
        db.rollback()
        raise HTTPException(409, str(exc)) from exc
    return page(request, "retention_result.html", counts=scope.counts)


@router.post(BASE + "/regeln/{kind}", tags=["admin"])
def configure_rule(
    kind: str,
    request: Request,
    days: int = Form(ge=1, le=36500),
    mode: str = Form(),
    recipient: str = Form(""),
    digest: str = Form(""),
    admin_user=admin,
    db: Session = database,
):
    if kind not in RULES or mode not in MODES:
        raise HTTPException(422, "Ungültige Regel.")
    try:
        address = validate_email_address(recipient) if mode == "confirm" else None
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    rule = RetentionPolicy(kind=kind, days=days, mode=mode, recipient=address)
    if not digest:
        return preview_page(db, request, "rule", kind, proposed_policy=rule)
    reserve_sqlite_writer(db)
    saved = db.scalar(
        select(RetentionPolicy).where(RetentionPolicy.kind == kind).with_for_update()
    )
    scope = deletion_scope(db, "rule", kind, proposed_policy=rule, lock=True)
    if digest != scope.digest:
        raise HTTPException(
            409, "Die Vorschau ist veraltet. Bitte die Auswirkungen erneut prüfen."
        )
    if saved is None:
        db.add(rule)
    elif (saved.days, saved.mode, saved.recipient) != (days, mode, address):
        saved.days, saved.mode, saved.recipient = days, mode, address
        saved.notified_scope = None
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            409, "Die Regel wurde geändert. Bitte erneut prüfen."
        ) from exc
    return RedirectResponse(BASE, status_code=303)


@router.get(BASE + "/archiv", tags=["admin"])
def archive_inventory(
    request: Request,
    nach: int = Query(default=0, ge=0),
    admin_user=manager,
    db: Session = database,
):
    archived = db.execute(
        select(Event.id, Event.name, Event.archived_at)
        .where(Event.status == EventStatus.archived, Event.id > nach)
        .order_by(Event.id)
        .limit(BATCH_SIZE + 1)
    ).all()
    policy = db.get(RetentionPolicy, "events")
    rows = [
        (item, due_date(item.archived_at, policy)) for item in archived[:BATCH_SIZE]
    ]
    return page(
        request,
        "retention_archive.html",
        utc=as_utc,
        rows=rows,
        policy=policy,
        next_id=rows[-1][0].id if len(archived) > BATCH_SIZE else None,
        now=utcnow(),
    )


@router.get(BASE + "/archiv/{ident}", tags=["admin"])
def review_archive(
    request: Request, ident: int, admin_user=manager, db: Session = database
):
    event = db.get(Event, ident)
    if not event or event.status != EventStatus.archived:
        raise HTTPException(404, "Archivierte Veranstaltung nicht gefunden.")
    evidence = archive_evidence(db, event)
    policy = db.get(RetentionPolicy, "events")
    return page(
        request,
        "retention_archive_event.html",
        utc=as_utc,
        event=event,
        evidence=evidence,
        version=review_key(event, policy),
        policy=policy,
        due=due_date(event.archived_at or (evidence and evidence.created_at), policy),
    )


@router.post(BASE + "/archiv/{ident}/fristbeginn", tags=["admin"])
def set_archive_start(
    ident: int,
    source: str = Form(),
    version: str = Form(),
    evidence_id: int | None = Form(None),
    admin_user=manager,
    db: Session = database,
):
    if source not in {"now", "audit"}:
        raise HTTPException(422, "Bitte den Fristbeginn auswählen.")
    reserve_sqlite_writer(db)
    policy = db.scalar(
        select(RetentionPolicy)
        .where(RetentionPolicy.kind == "events")
        .with_for_update()
    )
    event = event_for_update(db, ident)
    if not event or event.status != EventStatus.archived:
        raise HTTPException(409, "Die Veranstaltung ist nicht mehr archiviert.")
    if event.archived_at is None:
        if version != review_key(event, policy):
            raise HTTPException(
                409, "Veranstaltung oder Löschregel geändert. Bitte erneut prüfen."
            )
        start = utcnow()
        if source == "audit":
            entry = archive_evidence(db, event)
            if entry is None or entry.id != evidence_id:
                raise HTTPException(
                    409, "Der Archivnachweis hat sich geändert. Bitte erneut prüfen."
                )
            start = entry.created_at
        event.archived_at = start
        record_audit(
            db,
            action="event.retention_started",
            entity_type="event",
            entity_id=event.id,
            actor=admin_user.user_id or "manager",
            changes={"source": source, "start": start.isoformat()},
        )
        db.commit()
    return RedirectResponse(f"{BASE}/archiv/{ident}", status_code=303)
