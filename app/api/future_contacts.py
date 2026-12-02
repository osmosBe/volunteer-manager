"""Public confirmation links and authorized, previewed outreach."""

from datetime import timedelta
from secrets import token_urlsafe
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.permissions import has_permission, require_admin_access
from app.database.session import get_db
from app.models import FutureContact
from app.models.core import utcnow
from app.models.future_contact import ContactPolicy
from app.services.contact_mail import (
    eligible_selected,
    preview_signature,
    queue_campaign,
    render_contact_copy,
)
from app.services.contact_schedule import (
    configure,
    confirm_erasure,
    due_contacts,
    proposed_rule,
    scope,
)
from app.services.future_contacts import (
    RENEWAL_TEXT,
    check_link,
    contact_policy,
    dates,
    remove_contact,
    renew,
    valid_contacts_query,
)
from app.services.mail_delivery import (
    BATCH_LIMIT,
    deliver_automatic_ids,
    outbox_transport,
)
from app.services.mail_templates import get_mail_template
from app.template_engine import templates

router = APIRouter()
manager = Depends(require_admin_access("manager"))
admin = Depends(require_admin_access())
database = Depends(get_db)
CAMPAIGN = "/admin/wiederkontakt"
POLICY = "/admin/datenschutz/wiederkontakt"
ACTION = "/anmeldung/wiederkontakt/{contact_id}/{action}/{token}"


def page(request, template, **values):
    return templates.TemplateResponse(template, {"request": request, **values})


@router.get(CAMPAIGN, tags=["admin"])
def campaign_page(request: Request, db: Session = database, admin_user=manager):
    policy = contact_policy(db)
    return page(
        request,
        "contact_campaign.html",
        contacts=db.scalars(
            valid_contacts_query(policy, utcnow()).order_by(FutureContact.email)
        ).all(),
        policy=policy,
        result=request.session.pop("contact_dispatch_result", None),
    )


def recipient_ids(selected, selected_ids):
    # Older forms and browsers without JavaScript submit repeated checkboxes.
    # The compact form uses a single field for any number of recipients.
    if not selected_ids:
        return selected or []
    if selected:
        raise ValueError("Die Auswahl wurde mehrfach übermittelt.")
    parts = selected_ids.split(",")
    if any(
        not item.isascii() or not item.isdecimal() or len(item) > 19 for item in parts
    ):
        raise ValueError("Die Empfängerauswahl ist ungültig.")
    return [int(item) for item in parts]


@router.post(CAMPAIGN + "/vorschau", tags=["admin"])
def campaign_preview(
    request: Request,
    subject: Annotated[str, Form(min_length=1, max_length=255)],
    body: Annotated[str, Form(min_length=1, max_length=10000)],
    selected: Annotated[list[int] | None, Form()] = None,
    selected_ids: Annotated[str, Form()] = "",
    db: Session = database,
    admin_user=manager,
):
    policy = contact_policy(db)
    template = get_mail_template(db, "future_opportunity")
    try:
        if not subject.strip() or not body.strip():
            raise ValueError("Betreff und Nachricht dürfen nicht leer sein.")
        rows = eligible_selected(db, policy, recipient_ids(selected, selected_ids))
        shown_subject, shown_body, shown_html = render_contact_copy(
            db,
            template,
            {
                "opportunity_text": body,
                "opportunity_subject": subject,
                "pronouns": "",
                "withdrawal_url": "https://example.invalid/widerrufen",
            },
        )
    except ValueError as exc:
        raise HTTPException(422, detail=str(exc)) from exc
    request.session["outreach_preview"] = {
        "nonce": token_urlsafe(24),
        "signature": preview_signature(subject, body, rows, template),
        "until": int((utcnow() + timedelta(minutes=30)).timestamp()),
        "actor": admin_user.user_id,
    }
    return page(
        request,
        "contact_preview.html",
        rows=rows,
        subject=subject,
        body=body,
        shown_subject=shown_subject,
        shown_body=shown_body,
        shown_html=shown_html,
    )


@router.post(CAMPAIGN + "/senden", tags=["admin"])
def campaign_send(
    request: Request,
    subject: Annotated[str, Form(max_length=255)],
    body: Annotated[str, Form(max_length=10000)],
    selected: Annotated[list[int] | None, Form()] = None,
    selected_ids: Annotated[str, Form()] = "",
    db: Session = database,
    admin_user=manager,
):
    preview = request.session.pop("outreach_preview", None)
    if (
        not preview
        or preview["until"] < utcnow().timestamp()
        or preview["actor"] != admin_user.user_id
    ):
        raise HTTPException(409, detail="Vorschau abgelaufen. Bitte erneut prüfen.")
    try:
        ids = queue_campaign(
            db,
            preview["signature"],
            preview["nonce"],
            subject,
            body,
            recipient_ids(selected, selected_ids),
        )
    except ValueError as exc:
        db.rollback()
        raise HTTPException(409, detail=str(exc)) from exc
    sent = (
        deliver_automatic_ids(db, ids[:BATCH_LIMIT], outbox_transport(db)) if ids else 0
    )
    request.session["contact_dispatch_result"] = (
        f"{len(ids)} Nachrichten eingereiht, davon {sent} sofort übergeben."
    )
    return RedirectResponse(CAMPAIGN, status_code=303)


@router.get(POLICY, tags=["admin"])
def policy_page(request: Request, db: Session = database, admin_user=manager):
    policy = contact_policy(db)
    now = utcnow()
    due = due_contacts(db, policy, now)
    schedule = contact_dates(db, policy)
    return page(
        request,
        "contact_policy.html",
        policy=policy,
        schedule=schedule,
        due=due,
        blocked=due_contacts(db, policy, now, blocked=True),
        scope=scope(policy, due),
        can_configure=has_permission(admin_user, "admin", db=db),
    )


@router.post(POLICY + "/versandlimit", tags=["admin"])
def change_rate(
    count: Annotated[int, Form(ge=1, le=1000000)],
    minutes: Annotated[int, Form(ge=1, le=10080)],
    db: Session = database,
    admin_user=admin,
):
    policy = contact_policy(db, lock=True)
    policy.rate_count, policy.rate_minutes = count, minutes
    db.commit()
    return RedirectResponse(POLICY, status_code=303)


def contact_dates(db, policy):
    return [
        (c.email, *dates(c, policy))
        for c in db.scalars(select(FutureContact).order_by(FutureContact.email))
    ]


@router.post(POLICY + "/regel/vorschau", tags=["admin"])
def preview_policy(
    request: Request,
    mode: Annotated[str, Form()],
    duration: Annotated[int | None, Form()] = None,
    lead: Annotated[int | None, Form()] = None,
    email: Annotated[str, Form()] = "",
    db: Session = database,
    admin_user=admin,
):
    try:
        mode, duration, lead, email = proposed_rule(mode, duration, lead, email)
    except ValueError as exc:
        raise HTTPException(422, detail=str(exc)) from exc
    proposal = ContactPolicy(
        id=1,
        mode=mode,
        duration_days=duration,
        reminder_days=lead,
        approval_email=email,
    )
    return page(
        request,
        "contact_rule_preview.html",
        rule=proposal,
        schedule=contact_dates(db, proposal),
    )


@router.post(POLICY + "/regel", tags=["admin"])
def change_policy(
    mode: Annotated[str, Form()],
    duration: Annotated[int | None, Form()] = None,
    lead: Annotated[int | None, Form()] = None,
    email: Annotated[str, Form()] = "",
    db: Session = database,
    admin_user=admin,
):
    try:
        configure(db, mode, duration, lead, email)
    except ValueError as exc:
        raise HTTPException(422, detail=str(exc)) from exc
    return RedirectResponse(POLICY, status_code=303)


@router.post(POLICY + "/loeschen", tags=["admin"])
def erase_contacts(
    expected: Annotated[str, Form()], db: Session = database, admin_user=manager
):
    try:
        confirm_erasure(
            db,
            expected,
            "admin" if has_permission(admin_user, "admin", db=db) else "manager",
        )
    except ValueError as exc:
        raise HTTPException(409, detail=str(exc)) from exc
    return RedirectResponse(POLICY, status_code=303)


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
