"""Read-only invitation import preview for event administrators."""

from dataclasses import replace
from hashlib import sha256
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from itsdangerous import BadData, URLSafeTimedSerializer
from python_multipart.exceptions import MultipartParseError
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile

from app.auth import permissions
from app.auth.permissions import require_admin_access, require_permission
from app.config.settings import get_settings
from app.database.session import get_db
from app.models import Event, EventInvitation, EventInvitationManager, EventStatus
from app.services.email_addresses import EmailAddressError
from app.services.event_archive import event_for_update
from app.services.event_invitations import (
    can_manage_invitations,
    import_recipients,
    invitation_preview_rows,
    opt_out_invitation,
)
from app.services.invitation_import import (
    MAX_ROWS,
    MAX_UPLOAD,
    ImportPreviewError,
    InvitationRow,
    invitation_xlsx_preview,
)
from app.template_engine import templates

router = APIRouter(tags=["admin"])
db_dependency = Depends(get_db)
admin_dependency = Depends(require_permission("admin"))
manager_dependency = Depends(require_admin_access("manager"))
PATH = "/admin/veranstaltungen/{event_id}/einladungen/import"
MAX_REQUEST_BYTES = MAX_UPLOAD + 16 * 1024
PREVIEW_AGE_SECONDS = 15 * 60
PAGE_LIMIT = 50


def _preview_signer():
    secret = get_settings().session_secret
    if secret is None:
        return None
    return URLSafeTimedSerializer(
        secret.get_secret_value(), salt="event-invite-preview-v1"
    )


def _claims(event_id, actor, payload):
    return [event_id, sha256(actor.encode()).hexdigest(), sha256(payload).hexdigest()]


def _eligible_mask(rows):
    eligible = 0
    for row in rows:
        if row.status == "valid":
            eligible |= 1 << (row.number - 2)
    return eligible


def _actor(user):
    return user.user_id or user.email or ""


def _routes(event_id):
    return f"/admin/veranstaltungen/{event_id}/einladungen/import"


def _render(
    request,
    event,
    *,
    rows=(),
    error=None,
    status=200,
    token=None,
    recipients=(),
    page=1,
    has_more=False,
    summary=None,
    confirm_ready=True,
    grants=None,
    selection=None,
):
    response = templates.TemplateResponse(
        "admin_invitation_import.html",
        {
            "request": request,
            "event": event,
            "rows": rows,
            "error": error,
            "token": token,
            "recipients": recipients,
            "page": page,
            "has_more": has_more,
            "summary": summary,
            "confirm_ready": confirm_ready,
            "grants": grants,
            "selection": selection,
        },
        status_code=status,
    )
    response.headers["Cache-Control"] = "no-store"
    return response


def _require_access(db, event_id, actor):
    if not can_manage_invitations(db, event_id, actor):
        raise HTTPException(status_code=403)


def _event(db, event_id, actor):
    _require_access(db, event_id, actor)
    event = db.get(Event, event_id)
    if event is None:
        raise HTTPException(status_code=404)
    return event


@router.get(PATH)
def invitation_import_form(
    event_id: int,
    request: Request,
    db: Session = db_dependency,
    admin_user=manager_dependency,
    page: int = Query(default=1, ge=1, le=10000),
):
    event = _event(db, event_id, admin_user)
    entries = list(
        db.scalars(
            select(EventInvitation)
            .where(
                EventInvitation.event_id == event_id,
                EventInvitation.opted_out_at.is_(None),
            )
            .order_by(EventInvitation.id)
            .offset((page - 1) * PAGE_LIMIT)
            .limit(PAGE_LIMIT + 1)
        )
    )
    grants = None
    if permissions.has_permission(admin_user, "admin", db=db):
        grants = list(
            db.scalars(
                select(EventInvitationManager)
                .where(EventInvitationManager.event_id == event_id)
                .order_by(EventInvitationManager.id)
            )
        )
    return _render(
        request,
        event,
        grants=grants,
        recipients=entries[:PAGE_LIMIT],
        page=page,
        has_more=len(entries) > PAGE_LIMIT,
    )


async def _upload(request: Request, *, fields=()):
    if request.headers.get("content-type", "").split(";")[0] != "multipart/form-data":
        raise ImportPreviewError("Bitte eine Excel-Datei (.xlsx) auswählen.")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_REQUEST_BYTES:
            raise ImportPreviewError("Die Excel-Datei darf höchstens 2 MiB groß sein.")
        body.extend(chunk)

    async def receive():
        return {"type": "http.request", "body": bytes(body), "more_body": False}

    bounded_request = Request(request.scope, receive)
    try:
        async with bounded_request.form(max_files=1, max_fields=len(fields)) as form:
            upload = form.get("file")
            if (
                len(form) != len(fields) + 1
                or set(form) != {"file", *fields}
                or not isinstance(upload, UploadFile)
                or not (upload.filename or "").lower().endswith(".xlsx")
            ):
                raise ImportPreviewError("Bitte eine Excel-Datei (.xlsx) auswählen.")
            values = {name: form[name] for name in fields}
            if any(
                not isinstance(value, str) or len(value) > 768
                for value in values.values()
            ):
                raise ImportPreviewError("Die Bestätigungsdaten sind ungültig.")
            return await upload.read(MAX_UPLOAD + 1), values
    except (HTTPException, MultipartParseError) as exc:
        raise ImportPreviewError(
            "Die hochgeladene Datei konnte nicht gelesen werden."
        ) from exc


@router.post(PATH)
async def invitation_import_preview(
    event_id: int,
    request: Request,
    db: Session = db_dependency,
    admin_user=manager_dependency,
):
    event = _event(db, event_id, admin_user)
    try:
        payload, _ = await _upload(request)
        rows = await run_in_threadpool(invitation_xlsx_preview, payload)
        _require_access(db, event_id, admin_user)
        rows = invitation_preview_rows(db, event_id, rows)
    except ImportPreviewError as exc:
        return _render(request, event, error=str(exc), status=422)
    signer = _preview_signer()
    actor = _actor(admin_user)
    ready = bool(signer and actor)
    token = (
        signer.dumps(
            [*_claims(event_id, actor, payload), format(_eligible_mask(rows), "x")]
        )
        if ready
        and event.status not in {EventStatus.archived, EventStatus.completed}
        and any(row.status == "valid" for row in rows)
        else None
    )
    return _render(request, event, rows=rows, token=token, confirm_ready=ready)


@router.post(PATH + "/uebernehmen")
async def invitation_import_confirm(
    event_id: int,
    request: Request,
    db: Session = db_dependency,
    admin_user=manager_dependency,
):
    event = _event(db, event_id, admin_user)
    try:
        payload, fields = await _upload(
            request, fields=("token", "source", "authorized")
        )
        signer = _preview_signer()
        actor = _actor(admin_user)
        if not signer or not actor or fields["authorized"] != "yes":
            raise ImportPreviewError("Bitte bestätige die zulässige Nutzung der Liste.")
        try:
            claims = signer.loads(fields["token"], max_age=PREVIEW_AGE_SECONDS)
        except BadData as exc:
            raise ImportPreviewError("Bitte erstelle eine neue Vorschau.") from exc
        if (
            not isinstance(claims, list)
            or len(claims) != 4
            or claims[:3] != _claims(event_id, actor, payload)
        ):
            raise ImportPreviewError(
                "Datei oder Veranstaltung passt nicht zur Vorschau."
            )
        try:
            eligible = int(claims[3], 16)
        except (ValueError, TypeError) as exc:
            raise ImportPreviewError("Bitte erstelle eine neue Vorschau.") from exc
        if not 0 < eligible < (1 << MAX_ROWS):
            raise ImportPreviewError("Bitte erstelle eine neue Vorschau.")
        parsed = await run_in_threadpool(invitation_xlsx_preview, payload)
        rows = tuple(
            (
                row
                if eligible & (1 << (row.number - 2))
                else replace(row, status="excluded")
            )
            for row in parsed
        )
        imported, skipped = import_recipients(
            db,
            event_id,
            rows,
            source=fields["source"],
            assert_access=lambda: _require_access(db, event_id, admin_user),
        )
    except ImportPreviewError as exc:
        return _render(request, event, error=str(exc), status=422)
    return _render(request, event, summary=(imported, skipped))


@router.post(PATH + "/sperren")
def invitation_omit_address(
    event_id: int,
    request: Request,
    email: str = Form(max_length=255),
    db: Session = db_dependency,
    admin_user=manager_dependency,
):
    event = _event(db, event_id, admin_user)
    try:
        opt_out_invitation(
            db,
            event_id,
            email,
            assert_access=lambda: _require_access(db, event_id, admin_user),
        )
    except (ImportPreviewError, EmailAddressError):
        return _render(
            request, event, error="Die E-Mail-Adresse ist ungültig.", status=422
        )
    return RedirectResponse(_routes(event_id), status_code=303)


@router.post(PATH + "/berechtigung")
def change_invitation_event_grant(
    event_id: int,
    request: Request,
    subject: str = Form(max_length=255),
    action: str = Form(max_length=8),
    db: Session = db_dependency,
    admin_user=admin_dependency,
):
    subject = subject.strip()
    event = event_for_update(db, event_id)
    if event is None:
        raise HTTPException(status_code=404)
    if (
        not subject
        or not subject.isascii()
        or any(ord(char) <= 32 or ord(char) == 127 for char in subject)
        or "@" in subject
        or action not in {"grant", "revoke"}
        or (action == "grant" and event.status == EventStatus.archived)
    ):
        return _render(
            request, event, error="Benutzer-ID oder Aktion ist ungültig.", status=422
        )
    grant = db.scalar(
        select(EventInvitationManager).where(
            EventInvitationManager.event_id == event_id,
            EventInvitationManager.subject == subject,
        )
    )
    if grant is None and action == "grant":
        db.add(EventInvitationManager(event_id=event_id, subject=subject))
    elif grant is not None and action == "revoke":
        db.delete(grant)
    db.commit()
    return RedirectResponse(_routes(event_id), status_code=303)


@router.post(PATH + "/auswahl")
def preview_invitation_recipients(
    event_id: int,
    request: Request,
    recipient_ids: Annotated[list[int], Form(max_length=PAGE_LIMIT)],
    db: Session = db_dependency,
    admin_user=manager_dependency,
):
    event = _event(db, event_id, admin_user)
    if not 0 < len(recipient_ids) <= PAGE_LIMIT or len(set(recipient_ids)) != len(
        recipient_ids
    ):
        return _render(
            request, event, error="Bitte die Empfänger erneut wählen.", status=422
        )
    entries = list(
        db.scalars(
            select(EventInvitation)
            .where(
                EventInvitation.event_id == event_id,
                EventInvitation.id.in_(recipient_ids),
            )
            .order_by(EventInvitation.id)
        )
    )
    if len(entries) != len(recipient_ids):
        return _render(
            request, event, error="Bitte die Empfänger erneut wählen.", status=422
        )
    candidates = tuple(
        InvitationRow(
            row.id, "valid", row.email, row.first_name or "", row.last_name or ""
        )
        for row in entries
        if row.opted_out_at is None and row.email
    )
    current = invitation_preview_rows(db, event_id, candidates)
    selected = tuple(row for row in current if row.status == "listed")
    return _render(request, event, selection=(selected, len(entries) - len(selected)))
