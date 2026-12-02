from sqlalchemy import select

from app.models import Event, FutureContact, Volunteer
from app.models.core import utcnow
from app.services.future_contacts import (
    CONSENT_TEXT,
    contact_ids_losing_source,
    reassign_contact_sources,
    withdraw_address,
)
from app.services.registrations import (
    issue_email_verification_token,
    verify_email_token,
)
from tests.test_mail_delivery import build_mail_database


def volunteer(db, email, slug, opt=True):
    v = Volunteer(
        event=Event(name="Fiktives Event", slug=slug),
        email=email,
        email_normalized=email,
        email_hash="fixture",
        first_name="Demo",
        last_name="Person",
        pronouns="sie/ihr",
        future_contact_consent=opt,
        future_contact_text=CONSENT_TEXT if opt else None,
        future_contact_consented_at=utcnow() if opt else None,
        contact_consent=True,
        consented_at=utcnow(),
    )
    db.add(v)
    db.flush()
    return v


def test_registration_verification_dedup_later_withdrawal_and_alternative_source(
    tmp_path,
):
    with build_mail_database(tmp_path)() as db:
        email = "fixture@example.invalid"
        first, second, stale = [
            volunteer(db, email, slug) for slug in ("one", "two", "pending")
        ]
        first_token, second_token, stale_token = [
            issue_email_verification_token(v) for v in (first, second, stale)
        ]
        db.commit()
        assert db.scalar(select(FutureContact)) is None
        verify_email_token(db, first_token)
        verify_email_token(db, second_token)
        c = db.scalars(select(FutureContact)).one()
        assert c.source_volunteer_id == second.id
        assert c.pronouns == "sie/ihr"
        assert not contact_ids_losing_source(db, [second.id])
        assert contact_ids_losing_source(db, [first.id, second.id]) == [c.id]
        reassign_contact_sources(db, [second.id])
        assert c.source_volunteer_id == first.id
        withdraw_address(db, email)
        db.commit()
        verify_email_token(db, stale_token)
        assert db.scalar(select(FutureContact)) is None
        assert not first.future_contact_consent and not second.future_contact_consent


def test_new_opt_in_has_its_own_text_and_clock(tmp_path):
    from dataclasses import replace

    from app.services.registrations import create_registration, update_registration
    from tests.test_registration_service import make_event_and_shifts, registration_data

    with build_mail_database(tmp_path)() as db:
        event, shift, _ = make_event_and_shifts(db)
        data = registration_data()
        registration = create_registration(db, event, data, [shift.id])
        v = registration.volunteer
        original = v.consented_at
        assert v.future_contact_consented_at is None
        token = issue_email_verification_token(v)
        db.commit()
        verify_email_token(db, token)
        update_registration(
            db, v, replace(data, future_contact_consent=True), [shift.id]
        )
        c = db.scalars(select(FutureContact)).one()
        assert c.consent_text == v.future_contact_text == CONSENT_TEXT
        assert v.future_contact_consented_at == c.consented_at
        assert v.consented_at == original
        update_registration(db, v, data, [shift.id])
        assert v.future_contact_consented_at is None and v.future_contact_text is None
        assert v.consented_at == original
        assert not db.scalar(select(FutureContact))
