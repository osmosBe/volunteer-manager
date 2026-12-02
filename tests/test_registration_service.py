import re
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app.config.settings import get_settings
from app.database.base import Base
from app.database.session import create_database_engine
from app.models import (
    AgeGroup,
    AssignmentStatus,
    Event,
    EventStatus,
    OutboxMessage,
    Shift,
    ShiftAssignment,
    ShiftStatus,
    VolunteerStatus,
)
from app.services.admin import anonymize_volunteer, reject_volunteer
from app.services.edit_recovery import redeem_edit_link, request_edit_link
from app.services.mail_links import set_mail_origin
from app.services.registrations import (
    RegistrationData,
    RegistrationError,
    cancel_assignment,
    create_registration,
    get_volunteer_by_edit_token,
    update_registration,
    verify_email_token,
)


@pytest.fixture()
def db(tmp_path):
    engine = create_database_engine(f"sqlite:///{tmp_path / 'registrations.db'}")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    with Session() as session:
        yield session


def make_event_and_shifts(db, *, needed_count=2, waitlist_capacity=1):
    start = datetime.now(timezone.utc) + timedelta(days=3)
    event = Event(
        name="Volunteer Test",
        slug="volunteer-test",
        is_public=True,
        status=EventStatus.registration_open,
        registration_opens_at=start - timedelta(days=10),
        registration_closes_at=start + timedelta(days=1),
    )
    first = Shift(
        event=event,
        title="Info",
        starts_at=start,
        ends_at=start + timedelta(hours=2),
        needed_count=needed_count,
        waitlist_capacity=waitlist_capacity,
        status=ShiftStatus.open,
    )
    second = Shift(
        event=event,
        title="Abbau",
        starts_at=start + timedelta(hours=3),
        ends_at=start + timedelta(hours=5),
        needed_count=needed_count,
        waitlist_capacity=waitlist_capacity,
        status=ShiftStatus.open,
    )
    db.add_all([event, first, second])
    db.commit()
    return event, first, second


def registration_data(email="person@example.org"):
    return RegistrationData(
        first_name="Alex",
        last_name="Test",
        email=email,
        birth_date=date(1990, 1, 1),
        contact_consent=True,
    )


@pytest.mark.parametrize(
    ("field_name", "value"),
    [
        ("first_name", "A" * 101),
        ("last_name", "B" * 101),
        ("phone", "1" * 51),
        ("pronouns", "P" * 101),
    ],
)
@pytest.mark.parametrize("operation", ["create", "update"])
def test_registration_rejects_contact_values_longer_than_the_database_column(
    db, field_name, value, operation
):
    event, first, _ = make_event_and_shifts(db)
    data = replace(registration_data(), **{field_name: value})

    if operation == "update":
        existing = create_registration(
            db, event, registration_data("existing@example.invalid"), [first.id]
        )

    with pytest.raises(RegistrationError) as error:
        if operation == "create":
            create_registration(db, event, data, [first.id])
        else:
            update_registration(db, existing.volunteer, data, [first.id])

    assert error.value.field_name == field_name
    assert "maximal" in str(error.value)


def test_registration_confirms_available_shifts_and_stores_only_token_hash(db):
    event, first, second = make_event_and_shifts(db)

    result = create_registration(db, event, registration_data(), [first.id, second.id])

    assert result.edit_token
    assert result.edit_token != result.volunteer.edit_token_hash
    assert [item.assignment_status for item in result.assignments] == [
        AssignmentStatus.confirmed,
        AssignmentStatus.confirmed,
    ]
    assert db.scalar(
        select(OutboxMessage).where(OutboxMessage.volunteer_id == result.volunteer.id)
    )
    assert get_volunteer_by_edit_token(db, result.edit_token).id == result.volunteer.id
    assert get_volunteer_by_edit_token(db, "not-a-real-token") is None


def test_anonymization_revokes_issued_links_for_only_the_selected_registration(db):
    event, first, _ = make_event_and_shifts(db)
    selected = create_registration(db, event, registration_data(), [first.id])
    other = create_registration(
        db, event, registration_data("other@example.invalid"), [first.id]
    )
    notice = db.scalars(
        select(OutboxMessage).where(
            OutboxMessage.volunteer_id == selected.volunteer.id,
            OutboxMessage.kind == "email_verification",
        )
    ).one()
    token_match = re.search(r"email-bestaetigen/([A-Za-z0-9_-]+)", notice.body)
    assert token_match is not None
    assert selected.volunteer.email_verification_token_hash
    assert get_volunteer_by_edit_token(db, selected.edit_token) is selected.volunteer

    anonymize_volunteer(db, selected.volunteer)
    db.expire_all()

    assert get_volunteer_by_edit_token(db, selected.edit_token) is None
    assert verify_email_token(db, token_match.group(1)) is None
    assert get_volunteer_by_edit_token(db, other.edit_token) is other.volunteer
    assert db.get(ShiftAssignment, selected.assignments[0].id) is not None


def test_email_verification_is_one_time_and_records_confirmation(db):
    event, first, _ = make_event_and_shifts(db)
    result = create_registration(db, event, registration_data(), [first.id])
    message = db.scalar(
        select(OutboxMessage).where(
            OutboxMessage.volunteer_id == result.volunteer.id,
            OutboxMessage.kind == "email_verification",
        )
    )
    token_match = re.search(r"email-bestaetigen/([A-Za-z0-9_-]+)", message.body)
    assert token_match is not None
    token = token_match.group(1)
    assert result.volunteer.email_verified_at is None
    assert result.volunteer.email_verification_token_hash != token

    verified = verify_email_token(db, token)

    assert verified is not None
    assert verified.email_verified_at is not None
    assert verified.email_verification_token_hash is None
    assert verify_email_token(db, token) is None


def test_expired_email_verification_token_is_rejected(db):
    event, first, _ = make_event_and_shifts(db)
    result = create_registration(db, event, registration_data(), [first.id])
    message = db.scalar(
        select(OutboxMessage).where(
            OutboxMessage.volunteer_id == result.volunteer.id,
            OutboxMessage.kind == "email_verification",
        )
    )
    token_match = re.search(r"email-bestaetigen/([A-Za-z0-9_-]+)", message.body)
    assert token_match is not None
    result.volunteer.email_verification_sent_at = datetime.now(
        timezone.utc
    ) - timedelta(hours=73)
    db.commit()

    assert verify_email_token(db, token_match.group(1)) is None
    assert result.volunteer.email_verification_token_hash is None


def test_registration_uses_waitlist_when_shift_is_full(db):
    event, first, _ = make_event_and_shifts(db, needed_count=1, waitlist_capacity=1)
    create_registration(db, event, registration_data("one@example.org"), [first.id])

    waitlisted = create_registration(
        db, event, registration_data("two@example.org"), [first.id]
    )

    assert waitlisted.assignments[0].assignment_status == AssignmentStatus.waitlisted
    with pytest.raises(RegistrationError, match="Warteliste"):
        create_registration(
            db, event, registration_data("three@example.org"), [first.id]
        )


def test_registration_rejects_overlapping_shifts(db):
    event, first, second = make_event_and_shifts(db)
    second.starts_at = first.starts_at + timedelta(hours=1)
    second.ends_at = first.ends_at + timedelta(hours=1)
    db.commit()

    with pytest.raises(RegistrationError, match="überschneiden"):
        create_registration(db, event, registration_data(), [first.id, second.id])


def test_registration_rejects_invalid_email_but_allows_safe_demo_domain(db):
    event, first, _ = make_event_and_shifts(db)
    with pytest.raises(RegistrationError, match="gültige E-Mail-Adresse"):
        create_registration(db, event, registration_data("not-an-email"), [first.id])

    result = create_registration(
        db, event, registration_data("demo-person@example.invalid"), [first.id]
    )
    assert result.volunteer.email == "demo-person@example.invalid"


def test_event_and_shift_minor_rules_use_age_at_event_date(db):
    event, first, _ = make_event_and_shifts(db)
    event.starts_at = first.starts_at
    db.commit()
    event_day = event.starts_at.date()
    minor_data = RegistrationData(
        first_name="Jung",
        last_name="Test",
        email="minor@example.org",
        birth_date=date(event_day.year - 17, event_day.month, event_day.day),
        contact_consent=True,
    )

    with pytest.raises(RegistrationError, match="ab 18"):
        create_registration(db, event, minor_data, [first.id])

    event.allows_minors = True
    db.commit()
    with pytest.raises(RegistrationError, match="Schicht"):
        create_registration(db, event, minor_data, [first.id])

    first.allows_minors = True
    db.commit()
    result = create_registration(db, event, minor_data, [first.id])
    assert result.volunteer.age_group == AgeGroup.age_16_17


def test_future_birth_date_is_rejected_even_before_event_date(db):
    event, first, _ = make_event_and_shifts(db)
    event.allows_minors = True
    first.allows_minors = True
    db.commit()
    future_data = RegistrationData(
        first_name="Noch",
        last_name="Nicht geboren",
        email="future@example.org",
        birth_date=date.today() + timedelta(days=1),
        contact_consent=True,
    )

    with pytest.raises(RegistrationError, match="Zukunft"):
        create_registration(db, event, future_data, [first.id])


def test_cancelling_assignment_keeps_history_and_frees_capacity(db):
    event, first, _ = make_event_and_shifts(db, needed_count=1)
    result = create_registration(db, event, registration_data(), [first.id])

    cancel_assignment(db, result.volunteer, result.assignments[0].id)

    assignment = db.get(ShiftAssignment, result.assignments[0].id)
    assert assignment.assignment_status == AssignmentStatus.cancelled
    assert assignment.cancelled_at is not None
    replacement = create_registration(
        db, event, registration_data("new@example.org"), [first.id]
    )
    assert replacement.assignments[0].assignment_status == AssignmentStatus.confirmed


def test_update_registration_replaces_shifts_and_updates_contact_data(db):
    event, first, second = make_event_and_shifts(db)
    result = create_registration(db, event, registration_data(), [first.id])

    assignments = update_registration(
        db,
        result.volunteer,
        RegistrationData(
            first_name="Sam",
            last_name="Beispiel",
            email="sam@example.org",
            birth_date=date(1992, 2, 2),
            phone="+43 123",
            contact_consent=True,
            future_contact_consent=True,
        ),
        [second.id],
    )

    assert [assignment.shift_id for assignment in assignments] == [second.id]
    assert (
        db.get(ShiftAssignment, result.assignments[0].id).assignment_status
        == AssignmentStatus.cancelled
    )
    volunteer = db.get(type(result.volunteer), result.volunteer.id)
    assert volunteer.email == "sam@example.org"
    assert volunteer.phone == "+43 123"
    assert volunteer.future_contact_consent is True
    assert volunteer.email_verified_at is None
    assert volunteer.email_verification_token_hash is not None
    verification_messages = list(
        db.scalars(
            select(OutboxMessage).where(
                OutboxMessage.volunteer_id == volunteer.id,
                OutboxMessage.kind.in_(
                    ["email_verification", "email_changed_verification"]
                ),
            )
        )
    )
    assert len(verification_messages) == 2
    by_kind = {message.kind: message for message in verification_messages}
    assert by_kind["email_verification"].delivery_mode == "disabled"
    assert by_kind["email_changed_verification"].delivery_mode == "automatic"


def test_email_change_keeps_registration_and_assignment_confirmed(db, monkeypatch):
    event, first, _ = make_event_and_shifts(db)
    result = create_registration(db, event, registration_data(), [first.id])
    monkeypatch.setattr(get_settings(), "mail_link_allowed_hosts", ["join.example.org"])
    set_mail_origin(db, "https://join.example.org")
    result.volunteer.status = VolunteerStatus.assigned
    result.volunteer.email_verified_at = datetime.now(timezone.utc)
    db.commit()

    assignments = update_registration(
        db,
        result.volunteer,
        registration_data("changed@example.org"),
        [first.id],
    )

    assert assignments[0].assignment_status == AssignmentStatus.confirmed
    assert result.volunteer.status == VolunteerStatus.assigned
    assert result.volunteer.email_verified_at is None
    changed = db.scalars(
        select(OutboxMessage).where(OutboxMessage.kind == "email_changed_verification")
    ).one()
    assert "https://join.example.org/anmeldung/email-bestaetigen/" in changed.body


def test_update_registration_revives_a_cancelled_assignment(db):
    event, first, _ = make_event_and_shifts(db)
    result = create_registration(db, event, registration_data(), [first.id])
    cancel_assignment(db, result.volunteer, result.assignments[0].id)

    assignments = update_registration(
        db, result.volunteer, registration_data(), [first.id]
    )

    assert assignments[0].id == result.assignments[0].id
    assert assignments[0].assignment_status == AssignmentStatus.confirmed


@pytest.mark.parametrize("reason", ["expired", "changed", "revoked", "anonymized"])
def test_edit_link_recovery_respects_lifetime_and_current_access(db, reason):
    event, first, _ = make_event_and_shifts(db)
    registration = create_registration(db, event, registration_data(), [first.id])
    person = registration.volunteer
    recovery = request_edit_link(db, event, person.email)
    token = re.search(r"/verwaltungslink/([A-Za-z0-9_-]+)", recovery.body).group(1)
    if reason == "expired":
        person.edit_recovery_requested_at = datetime.now(timezone.utc) - timedelta(
            minutes=31
        )
    elif reason == "changed":
        update_registration(
            db, person, registration_data("changed@example.org"), [first.id]
        )
    elif reason == "revoked":
        person.edit_token_revoked_at = datetime.now(timezone.utc)
    else:
        anonymize_volunteer(db, person)
    db.commit()
    assert redeem_edit_link(db, token) is None
    if reason == "expired":
        assert request_edit_link(db, event, person.email) is not None
    if reason in {"revoked", "anonymized"}:
        assert request_edit_link(db, event, registration_data().email) is None


def test_address_collision_preserves_assignments_and_other_events(db):
    event, first, second = make_event_and_shifts(db)
    one = create_registration(db, event, registration_data(), [first.id])
    two = create_registration(
        db, event, registration_data("other@example.org"), [second.id]
    )
    with pytest.raises(RegistrationError) as error:
        update_registration(db, two.volunteer, registration_data(), [first.id])
    assert error.value.field_name == "email"
    assert two.volunteer.email == "other@example.org"
    assert [a.shift_id for a in two.volunteer.assignments] == [second.id]
    # Simulate distinct historical registrations from before the event address policy.
    two.volunteer.email_normalized = one.volunteer.email_normalized
    db.commit()
    assert request_edit_link(db, event, one.volunteer.email) is None
    assert (
        get_volunteer_by_edit_token(db, one.edit_token).id
        != get_volunteer_by_edit_token(db, two.edit_token).id
    )
    event.slug = "previous-event"
    db.commit()
    another, new_shift, _ = make_event_and_shifts(db)
    assert (
        create_registration(
            db, another, registration_data(), [new_shift.id]
        ).volunteer.event_id
        == another.id
    )


@pytest.mark.parametrize("action", ["email_change", "rejection"])
@pytest.mark.parametrize("state", ["pending", "attempted", "sent"])
def test_obsolete_participation_notice_preserves_delivery_history(db, action, state):
    event, first, _ = make_event_and_shifts(db)
    person = create_registration(db, event, registration_data(), [first.id]).volunteer
    instant = datetime.now(timezone.utc)
    notice = OutboxMessage(
        volunteer_id=person.id,
        kind="participation_confirmed",
        recipient_email=person.email,
        subject="Zusagemail",
        body="Fiktiver Inhalt",
        delivery_mode="manual",
        attempted_at=instant if state != "pending" else None,
        attempted_via="smtp" if state != "pending" else None,
        sent_at=instant if state == "sent" else None,
        last_error="submission_unknown" if state == "attempted" else None,
    )
    db.add(notice)
    db.commit()
    before = (notice.attempted_at, notice.sent_at, notice.last_error)

    if action == "email_change":
        update_registration(
            db, person, registration_data("neu@example.invalid"), [first.id]
        )
    else:
        reject_volunteer(db, person, "Fiktiver Test")
    db.refresh(notice)
    if state == "pending":
        assert notice.delivery_mode == "disabled"
    else:
        assert notice.delivery_mode == "manual"
        assert (notice.attempted_at, notice.sent_at, notice.last_error) == before
