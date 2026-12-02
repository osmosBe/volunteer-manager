"""Review and retain a returned guardian consent with its registration."""

from datetime import date
from hashlib import sha256
from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.api.pdf_documents import download_pdf, read_pdf
from app.auth.models import AuthenticatedUser
from app.auth.permissions import require_admin_access
from app.database.session import get_db, lock_for_update
from app.models import AgeGroup, Volunteer
from app.models.core import utcnow
from app.services.registrations import RegistrationError, validate_participant_age
from app.services.shift_capacity import ACTIVE_ASSIGNMENT_STATUSES

router = APIRouter(
    prefix="/admin/ehrenamtliche/{volunteer_id}/einwilligung",
    tags=["admin"],
)
Manager = Annotated[AuthenticatedUser, Depends(require_admin_access("manager"))]
DatabaseSession = Annotated[Session, Depends(get_db)]
MAX_SIGNED_PDF_MIB = 5


def _registration(db: Session, volunteer_id: int, *, for_update: bool) -> Volunteer:
    volunteer = db.get(Volunteer, volunteer_id)
    if volunteer is None:
        raise HTTPException(404)
    if for_update:
        lock_for_update(db, volunteer)
    if volunteer.anonymized_at or (
        for_update and volunteer.age_group == AgeGroup.adult
    ):
        raise HTTPException(404)
    return volunteer


@router.post("")
def save_guardian_consent(
    volunteer_id: int,
    db: DatabaseSession,
    admin_user: Manager,
    guardian_info: Annotated[str, Form(max_length=500)] = "",
    document: Annotated[UploadFile | None, File()] = None,
):
    data = (
        read_pdf(document, max_mib=MAX_SIGNED_PDF_MIB) if document is not None else None
    )
    volunteer = _registration(db, volunteer_id, for_update=True)
    new_info = guardian_info.strip() or None
    if volunteer.guardian_info != new_info or data is not None:
        volunteer.guardian_approved_at = None
    volunteer.guardian_info = new_info
    if data is not None:
        volunteer.guardian_document = data
        volunteer.guardian_document_digest = sha256(data).hexdigest()
    db.commit()
    return RedirectResponse(f"/admin/ehrenamtliche/{volunteer.id}", status_code=303)


@router.get("/dokument")
def download_guardian_document(
    volunteer_id: int, db: DatabaseSession, admin_user: Manager
):
    volunteer = _registration(db, volunteer_id, for_update=False)
    if not volunteer.guardian_document:
        raise HTTPException(404)
    return download_pdf(volunteer.guardian_document, "einwilligung.pdf")


@router.post("/freigeben")
def approve_guardian_consent(
    volunteer_id: int,
    db: DatabaseSession,
    admin_user: Manager,
    review_key: Annotated[str, Form(min_length=64, max_length=64)],
):
    volunteer = _registration(db, volunteer_id, for_update=True)
    if (
        not volunteer.guardian_has_document
        or volunteer.guardian_review_key != review_key
    ):
        raise HTTPException(409, "Bitte das aktuelle Dokument und die Angaben prüfen.")
    if volunteer.guardian_approved_at is None:
        volunteer.guardian_approved_at = utcnow()
        db.commit()
    return RedirectResponse(f"/admin/ehrenamtliche/{volunteer.id}", status_code=303)


@router.post("/geburtsdatum")
def correct_reviewed_birth_date(
    volunteer_id: int,
    db: DatabaseSession,
    admin_user: Manager,
    birth_date: Annotated[date, Form()],
    review_key: Annotated[str, Form(min_length=64, max_length=64)],
):
    volunteer = _registration(db, volunteer_id, for_update=True)
    if volunteer.guardian_review_key != review_key:
        raise HTTPException(
            409, "Die Anmeldung hat sich geändert. Bitte erneut prüfen."
        )
    shifts = [
        item.shift
        for item in volunteer.assignments
        if item.assignment_status in ACTIVE_ASSIGNMENT_STATUSES
    ]
    try:
        age_group = validate_participant_age(volunteer.event, shifts, birth_date)
    except RegistrationError as exc:
        raise HTTPException(422, str(exc)) from exc
    if volunteer.birth_date != birth_date or volunteer.age_group != age_group:
        volunteer.guardian_approved_at = None
    volunteer.birth_date = birth_date
    volunteer.birth_date_verified = True
    volunteer.age_group = age_group
    db.commit()
    return RedirectResponse(f"/admin/ehrenamtliche/{volunteer.id}", status_code=303)
