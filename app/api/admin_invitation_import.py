"""Read-only invitation import preview for event administrators."""

from dataclasses import replace

from fastapi import APIRouter, Depends, HTTPException, Request
from python_multipart.exceptions import MultipartParseError
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile

from app.auth.permissions import require_admin_access
from app.database.session import get_db
from app.models import Event, Volunteer
from app.services.invitation_import import (
    MAX_UPLOAD,
    ImportPreviewError,
    invitation_xlsx_preview,
)
from app.template_engine import templates

router = APIRouter(tags=["admin"])
db_dependency = Depends(get_db)
admin_dependency = Depends(require_admin_access("manager"))
PATH = "/admin/veranstaltungen/{event_id}/einladungen/import"
MAX_REQUEST_BYTES = MAX_UPLOAD + 16 * 1024


def _render(request, event, *, rows=(), error=None, status=200):
    response = templates.TemplateResponse(
        "admin_invitation_import.html",
        {"request": request, "event": event, "rows": rows, "error": error},
        status_code=status,
    )
    response.headers["Cache-Control"] = "no-store"
    return response


def _event(db, event_id):
    event = db.get(Event, event_id)
    if event is None:
        raise HTTPException(status_code=404)
    return event


@router.get(PATH)
def invitation_import_form(
    event_id: int,
    request: Request,
    db: Session = db_dependency,
    admin_user=admin_dependency,
):
    return _render(request, _event(db, event_id))


async def _xlsx_bytes(request: Request) -> bytes:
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
        async with bounded_request.form(max_files=1, max_fields=0) as form:
            upload = form.get("file")
            if (
                len(form) != 1
                or not isinstance(upload, UploadFile)
                or not (upload.filename or "").lower().endswith(".xlsx")
            ):
                raise ImportPreviewError("Bitte eine Excel-Datei (.xlsx) auswählen.")
            return await upload.read(MAX_UPLOAD + 1)
    except (HTTPException, MultipartParseError) as exc:
        raise ImportPreviewError(
            "Die hochgeladene Datei konnte nicht gelesen werden."
        ) from exc


def _mark_existing(db, event_id, rows):
    addresses = [row.email for row in rows if row.status == "valid"]
    if not addresses:
        return rows
    known = set(
        db.scalars(
            select(Volunteer.email_normalized).where(
                Volunteer.event_id == event_id,
                Volunteer.email_normalized.in_(addresses),
            )
        )
    )
    return tuple(
        (
            replace(row, status="existing")
            if row.status == "valid" and row.email in known
            else row
        )
        for row in rows
    )


@router.post(PATH)
async def invitation_import_preview(
    event_id: int,
    request: Request,
    db: Session = db_dependency,
    admin_user=admin_dependency,
):
    event = _event(db, event_id)
    try:
        payload = await _xlsx_bytes(request)
        rows = await run_in_threadpool(invitation_xlsx_preview, payload)
        rows = _mark_existing(db, event_id, rows)
    except ImportPreviewError as exc:
        return _render(request, event, error=str(exc), status=422)
    return _render(request, event, rows=rows)
