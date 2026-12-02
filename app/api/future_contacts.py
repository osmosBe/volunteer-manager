"""Public, explicit consent renewal and withdrawal."""

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.database.session import get_db
from app.services.future_contacts import (
    RENEWAL_TEXT,
    check_link,
    remove_contact,
    renew,
)
from app.template_engine import templates

router = APIRouter()

database = Depends(get_db)

ACTION = "/anmeldung/wiederkontakt/{contact_id}/{action}/{token}"


def page(request, template, **values):
    return templates.TemplateResponse(template, {"request": request, **values})


@router.get(ACTION)
def show_action(
    request: Request, contact_id: int, action: str, token: str, db: Session = database
):
    contact = check_link(db, contact_id, action, token)
    if contact is None:
        raise HTTPException(404, detail="Dieser Link ist nicht mehr gültig.")
    return page(
        request, "contact_action.html", action=action, consent=RENEWAL_TEXT, done=False
    )


@router.post(ACTION)
def perform_action(
    request: Request, contact_id: int, action: str, token: str, db: Session = database
):
    contact = check_link(db, contact_id, action, token, lock=True)
    if contact is None:
        raise HTTPException(404, detail="Dieser Link ist nicht mehr gültig.")
    if action == "widerrufen":
        remove_contact(db, contact)
    else:
        renew(db, contact)
    db.commit()
    return page(request, "contact_action.html", action=action, done=True)
