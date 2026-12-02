"""A registration can receive one explicit event-level acceptance."""

from dataclasses import replace
from unittest.mock import Mock

import pytest
from sqlalchemy import select

from app.models import (
    AssignmentStatus,
    EventStatus,
    OutboxMessage,
    SMTPConfiguration,
    Volunteer,
)
from app.models.core import OutboxSettings
from app.services import mail_delivery
from app.services.admin import reject_volunteer
from app.services.mail_templates import get_mail_template
from app.services.participation import approve_participation
from app.services.registrations import (
    cancel_assignment,
    create_registration,
    update_registration,
)
from tests import test_permission_routes
from tests.test_concurrent_bookings import verify_registration
from tests.test_mail_delivery import FakeSMTP
from tests.test_permission_routes import _role_header
from tests.test_registration_service import make_event_and_shifts, registration_data

permission_app = test_permission_routes.permission_app


def enable_smtp(db):
    db.add(
        SMTPConfiguration(
            host="local.invalid",
            port=25,
            use_starttls=False,
            from_email="test@example.invalid",
            enabled=True,
        )
    )
    db.commit()


@pytest.mark.parametrize("role", ["Volunteer.Manager", "Volunteer.Admin"])
def test_manager_decision_dispatches_only_confirmation_once(
    permission_app, monkeypatch, role
):
    client, sessions = permission_app
    monkeypatch.setattr(mail_delivery.smtplib, "SMTP", FakeSMTP)
    FakeSMTP.sent_messages.clear()
    with sessions() as db:
        event, shift, _ = make_event_and_shifts(db)
        signup = create_registration(db, event, registration_data(), [shift.id])
        volunteer_id = signup.volunteer.id
        assert signup.volunteer.participation_pending
        assert signup.assignments[0].assignment_status == AssignmentStatus.confirmed
        assert not signup.volunteer.participation_allows_checkin
        url = f"/admin/ehrenamtliche/{volunteer_id}/teilnahme-bestaetigen"
        assert client.post(url, headers=_role_header(role)).status_code == 409
        verify_registration(db, signup)
        assert not signup.volunteer.participation_allows_checkin
        # Closing self-registration still allows decisions about existing requests.
        event.status = EventStatus.registration_closed
        enable_smtp(db)
    for denied in ("Volunteer.CheckIn", "Volunteer.Police"):
        assert client.post(url, headers=_role_header(denied)).status_code == 403
    response = client.post(
        url,
        headers=_role_header(role),
        data={"return_to": "list"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert (
        response.headers["location"]
        == "/admin/ehrenamtliche?teilnahmeversand=versendet"
    )
    assert (
        client.post(url, headers=_role_header(role), follow_redirects=False)
        .headers["location"]
        .endswith("bereits-bestaetigt")
    )
    (mail,) = FakeSMTP.sent_messages
    assert "Volunteer Test" in mail["Subject"]
    with sessions() as db:
        assert db.get(Volunteer, volunteer_id).participation_allows_checkin
        statuses = dict(
            db.execute(select(OutboxMessage.kind, OutboxMessage.sent_at)).all()
        )
        assert statuses["participation_confirmed"]
        assert statuses["email_verification"] is None


def test_staff_unassigned_and_historic_waitlist_need_explicit_decision(permission_app):
    client, sessions = permission_app
    with sessions() as db:
        event, shift, _ = make_event_and_shifts(db, needed_count=1)
        event_id = event.id
        create_registration(
            db, event, registration_data("full@example.invalid"), [shift.id]
        )
        historic = create_registration(
            db, event, registration_data("legacy@example.invalid"), [shift.id]
        )
        historic.volunteer.participation_source = None
        historic.volunteer.participation_requested_at = None
        db.commit()
        verify_registration(db, historic)
        assert "Bestand" in historic.volunteer.participation_label
        assert historic.assignments[0].assignment_status == AssignmentStatus.waitlisted
        assert approve_participation(db, historic.volunteer, actor="staff")
        assert historic.assignments[0].assignment_status == AssignmentStatus.waitlisted
    staff = _role_header("Volunteer.Manager")
    created = client.post(
        "/admin/ehrenamtliche/neu",
        headers=staff,
        data={
            "event_id": event_id,
            "first_name": "Demo",
            "last_name": "Team",
            "email": "offline@example.invalid",
        },
        follow_redirects=False,
    )
    assert created.status_code == 303
    url = created.headers["location"] + "/teilnahme-bestaetigen"
    with sessions.begin() as db:
        volunteer = db.scalar(
            select(Volunteer).where(Volunteer.email == "offline@example.invalid")
        )
        volunteer_id = volunteer.id
        assert volunteer.email_verified_at is None and volunteer.participation_pending
        get_mail_template(db, "participation_confirmed").delivery_mode = "disabled"
    assert client.post(url, headers=staff).status_code == 409
    with sessions.begin() as db:
        assert db.get(Volunteer, volunteer_id).participation_confirmed_at is None
        get_mail_template(db, "participation_confirmed").delivery_mode = "manual"
    result = client.post(url, headers=staff, follow_redirects=False)
    assert result.headers["location"].endswith("teilnahmeversand=manuell")


@pytest.mark.parametrize("transport", ["smtp", "graph"])
@pytest.mark.parametrize("change", ["cancel", "address", "reject"])
def test_stale_confirmation_never_reaches_transport(
    permission_app, monkeypatch, transport, change
):
    _, sessions = permission_app
    with sessions() as db:
        event, shift, _ = make_event_and_shifts(db)
        data = registration_data()
        signup = create_registration(db, event, data, [shift.id])
        verify_registration(db, signup)
        message = approve_participation(db, signup.volunteer, actor="manager")
        volunteer_id, assignment_id, shift_id = (
            signup.volunteer.id,
            signup.assignments[0].id,
            shift.id,
        )
        enable_smtp(db)
        db.merge(OutboxSettings(id=1, transport=transport))
        db.commit()
        local_graph = Mock()
        monkeypatch.setattr(
            mail_delivery, "get_outbox_graph_service", lambda: local_graph
        )
        monkeypatch.setattr(mail_delivery.smtplib, "SMTP", FakeSMTP)
        FakeSMTP.sent_messages.clear()
        reserve = mail_delivery._reserve_delivery

        def reserve_and_change(*args, **kwargs):
            reservation = reserve(*args, **kwargs)
            with sessions() as editing:
                volunteer = editing.get(Volunteer, volunteer_id)
                if change == "cancel":
                    cancel_assignment(editing, volunteer, assignment_id)
                elif change == "address":
                    update_registration(
                        editing,
                        volunteer,
                        replace(data, email="changed@example.invalid"),
                        [shift_id],
                    )
                else:
                    reject_volunteer(editing, volunteer, reason="Test")
            return reservation

        monkeypatch.setattr(mail_delivery, "_reserve_delivery", reserve_and_change)
        with pytest.raises(mail_delivery.MailDeliveryError, match="nicht mehr gültig"):
            mail_delivery.send_outbox_message(db, message, transport=transport)
        local_graph.send.assert_not_called()
        assert FakeSMTP.sent_messages == []
        assert message.delivery_mode == "disabled"
        assert message.sent_at is None and message.attempted_at is None
