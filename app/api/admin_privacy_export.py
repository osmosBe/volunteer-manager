"""Private search, attribution and review before an individual access response."""

from typing import Annotated

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import PlainTextResponse
from sqlalchemy.orm import Session

from app.auth.models import AuthenticatedUser
from app.auth.permissions import require_permission
from app.database.session import get_db
from app.models import Volunteer
from app.services.privacy_export import find_candidates, render_copy
from app.template_engine import templates

PATH = "/admin/datenschutz/auskunft"
HEADERS = {"Cache-Control": "no-store"}
router = APIRouter(prefix=PATH)
Admin = Annotated[AuthenticatedUser, Depends(require_permission("admin"))]
Database = Annotated[Session, Depends(get_db)]


def page(request: Request, status_code: int = 200, **context):
    return templates.TemplateResponse(
        "admin_privacy_export.html",
        {"request": request, "path": PATH, **context},
        status_code=status_code,
        headers=HEADERS,
    )


@router.get("")
def export_form(request: Request, admin_user: Admin):
    return page(request)


@router.post("/suche")
def lookup(
    request: Request,
    db: Database,
    admin_user: Admin,
    addresses: Annotated[str, Form(max_length=5200)],
):
    try:
        candidates = find_candidates(db, addresses)
    except ValueError as exc:
        return page(request, 422, addresses=addresses, error=str(exc))
    return page(request, addresses=addresses, candidates=candidates)


@router.post("/vorschau")
def preview(
    request: Request,
    db: Database,
    admin_user: Admin,
    addresses: Annotated[str, Form(max_length=5200)],
    selected: Annotated[list[str] | None, Form()] = None,
    identity_checked: Annotated[bool, Form()] = False,
):
    try:
        candidates = find_candidates(db, addresses)
    except ValueError as exc:
        return page(request, 422, addresses=addresses, error=str(exc))
    try:
        if not identity_checked:
            raise ValueError("Bitte zuerst die Identität und die Zuordnung prüfen.")
        report = render_copy(db, candidates, selected or [])
    except ValueError as exc:
        return page(
            request, 422, addresses=addresses, candidates=candidates, error=str(exc)
        )
    review_records = [
        candidate.record
        for key, candidate in candidates.items()
        if key in selected
        and isinstance(candidate.record, Volunteer)
        and (candidate.record.guardian_has_document or candidate.record.guardian_info)
    ]
    return page(request, report=report, review_records=review_records)


@router.post("/download")
def download(
    request: Request,
    admin_user: Admin,
    report: Annotated[str, Form()],
    supplement: Annotated[str, Form()] = "",
    reviewed: Annotated[bool, Form()] = False,
):
    if not reviewed:
        return page(
            request,
            422,
            report=report,
            supplement=supplement,
            error="Bitte die Datenkopie und eventuelle Fremdangaben prüfen.",
        )
    text = report.rstrip() + "\n"
    if supplement.strip():
        text += "\nErgänzende Angaben der Organisation\n" + supplement.strip() + "\n"
    return PlainTextResponse(
        text,
        headers={
            **HEADERS,
            "Content-Disposition": 'attachment; filename="auskunft.txt"',
            "X-Content-Type-Options": "nosniff",
        },
    )
