"""A guardian's document and approval belong to one event registration."""

import hashlib
import re
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.models import (
    AgeGroup,
    AssignmentStatus,
    CheckIn,
    Event,
    OutboxMessage,
    Shift,
    ShiftAssignment,
    Volunteer,
)
from app.models.core import utcnow
from app.services.admin import anonymize_volunteer
from app.services.participation import approve_participation
from app.services.registrations import (
    RegistrationError,
    create_registration,
    update_registration,
    verify_email_token,
)
from tests import test_permission_routes
from tests.test_permission_routes import _role_header
from tests.test_registration_service import make_event_and_shifts, registration_data

permission_app = test_permission_routes.permission_app
PDF = b"%PDF-1.7\n1 0 obj << /Type /Catalog >> endobj\n%%EOF"


def minor_registration(db, slug):
    event = Event(slug=slug, name=slug, allows_minors=True)
    start = datetime.now(timezone.utc)
    shift = Shift(
        event=event,
        title="Infostand",
        starts_at=start,
        ends_at=start + timedelta(hours=1),
        needed_count=3,
    )
    volunteer = Volunteer(
        event=event,
        first_name="Demo",
        last_name="Person",
        email="demo@example.invalid",
        email_normalized="demo@example.invalid",
        email_hash="synthetic",
        age_group=AgeGroup.age_16_17,
    )
    assignment = ShiftAssignment(
        volunteer=volunteer, shift=shift, assignment_status=AssignmentStatus.confirmed
    )
    db.add(assignment)
    db.commit()
    return volunteer.id, assignment.id


@pytest.mark.parametrize("has_document", [True, False])
@pytest.mark.parametrize("approved", [True, False])
def test_checkin_requires_both_conditions_for_this_registration(
    permission_app, has_document, approved
):
    client, factory = permission_app
    with factory() as db:
        volunteer_id, assignment_id = minor_registration(db, "first")
        other_id, other_assignment_id = minor_registration(db, "second")
        volunteer = db.get(Volunteer, volunteer_id)
        if has_document:
            volunteer.guardian_document = PDF
            volunteer.guardian_document_digest = hashlib.sha256(PDF).hexdigest()
        if approved:
            volunteer.guardian_approved_at = utcnow()
        db.commit()

    role = _role_header("Volunteer.CheckIn")
    manager = _role_header("Volunteer.Manager")
    admin = _role_header("Volunteer.Admin")
    document_url = f"/admin/ehrenamtliche/{volunteer_id}/einwilligung/dokument"
    for path in ("/admin/check-in", f"/admin/check-in/scan/{assignment_id}"):
        page = client.get(path, headers=role)
        assert page.status_code == 200
        assert (f'action="/admin/check-in/{assignment_id}"' in page.text) == (
            has_document and approved
        )
        assert ">U18</span>" in page.text
        assert "/einwilligung/dokument" not in page.text
        if has_document and approved:
            assert "Einwilligung geprüft" in page.text
        for viewer in (manager, admin):
            privileged = client.get(path, headers=viewer)
            assert privileged.status_code == 200
            assert (f'href="{document_url}"' in privileged.text) == has_document
    assert client.get(document_url, headers=role).status_code == 403
    result = client.post(
        f"/admin/check-in/{assignment_id}", headers=role, follow_redirects=False
    )
    assert result.status_code == (303 if has_document and approved else 422)
    if has_document and approved:
        for path in ("/admin/check-in", f"/admin/check-in/scan/{assignment_id}"):
            checkout = client.get(path, headers=role)
            assert ">U18</span>" in checkout.text
            assert (
                f'action="/admin/check-in/{assignment_id}/check-out"' in checkout.text
            )
            assert document_url not in checkout.text
            assert document_url in client.get(path, headers=manager).text
    if not has_document:
        assert "das unterschriebene Dokument" in result.text
    if not approved:
        assert "die manuelle Freigabe" in result.text
    assert (
        client.post(f"/admin/check-in/{other_assignment_id}", headers=role).status_code
        == 422
    )
    with factory() as db:
        checked = list(db.scalars(select(CheckIn)))
        assert len(checked) == int(has_document and approved)
        assert db.get(Volunteer, other_id).guardian_document is None


def test_manager_upload_review_replacement_and_anonymization(permission_app):
    client, factory = permission_app
    with factory() as db:
        volunteer_id, assignment_id = minor_registration(db, "consent")
    url = f"/admin/ehrenamtliche/{volunteer_id}/einwilligung"
    manager = _role_header("Volunteer.Manager")
    checkin = _role_header("Volunteer.CheckIn")
    data = {"guardian_info": "Fiktive Bezugsperson"}
    files = {"document": ("return.pdf", PDF, "application/pdf")}
    review = {"review_key": "0" * 64}
    assert client.post(url, headers=checkin, data=data, files=files).status_code == 403
    assert (
        client.post(url + "/freigeben", headers=manager, data=review).status_code == 409
    )
    assert (
        client.post(
            url, headers=manager, files={"document": ("a.pdf", b"no PDF")}
        ).status_code
        == 422
    )
    assert (
        client.post(
            url, headers=manager, data=data, files=files, follow_redirects=False
        ).status_code
        == 303
    )
    with factory() as db:
        review = {"review_key": db.get(Volunteer, volunteer_id).guardian_review_key}
    resource = client.get(url + "/dokument", headers=manager)
    assert resource.content == PDF
    assert "no-store" in resource.headers["cache-control"]
    assert "attachment" in resource.headers["content-disposition"]
    assert client.get(url + "/dokument", headers=checkin).status_code == 403
    assert (
        client.post(url + "/freigeben", headers=checkin, data=review).status_code == 403
    )
    assert (
        client.post(
            url + "/freigeben", headers=manager, data=review, follow_redirects=False
        ).status_code
        == 303
    )
    changed = {
        "document": ("other.pdf", PDF.replace(b"1.7", b"1.6"), "application/pdf")
    }
    assert (
        client.post(
            url, headers=manager, data=data, files=changed, follow_redirects=False
        ).status_code
        == 303
    )
    assert (
        client.post(url + "/freigeben", headers=manager, data=review).status_code == 409
    )
    assert (
        client.post(f"/admin/check-in/{assignment_id}", headers=checkin).status_code
        == 422
    )
    with factory() as db:
        volunteer = db.get(Volunteer, volunteer_id)
        anonymize_volunteer(db, volunteer)
        assert volunteer.guardian_document is None
        assert volunteer.guardian_document_digest is None
        assert volunteer.guardian_info is None
        assert volunteer.guardian_approved_at is None
    assert client.get(url + "/dokument", headers=manager).status_code == 404


def test_verified_minor_gets_one_request_for_the_registration(permission_app):
    _, factory = permission_app
    with factory() as db:
        event, shift, _ = make_event_and_shifts(db)
        event.allows_minors = True
        shift.allows_minors = True
        today = date.today()
        result = create_registration(
            db,
            event,
            replace(
                registration_data(),
                birth_date=date(today.year - 17, 1, 1),
                guardian_info="Testbezugsperson",
            ),
            [shift.id],
        )
        assert result.volunteer.guardian_info == "Testbezugsperson"
        token = re.search(
            r"/email-bestaetigen/([\w-]+)", result.verification_message.body
        ).group(1)
        queued = []
        assert verify_email_token(db, token, on_new_message=queued.append) is not None
        assert verify_email_token(db, token, on_new_message=queued.append) is None
        assert len(queued) == 1
        assert queued[0].kind == "guardian_consent"
        assert queued[0].recipient_email == result.volunteer.email
        assert (
            db.scalars(
                select(OutboxMessage).where(OutboxMessage.kind == "guardian_consent")
            ).one()
            == queued[0]
        )


def test_identity_correction_requires_fresh_review_and_keeps_attendance(permission_app):
    client, factory = permission_app
    manager = _role_header("Volunteer.Manager")
    checkin = _role_header("Volunteer.CheckIn")
    with factory() as db:
        event, shift, _ = make_event_and_shifts(db)
        event.allows_minors = shift.allows_minors = True
        data = replace(
            registration_data(), birth_date=date(date.today().year - 17, 1, 1)
        )
        result = create_registration(db, event, data, [shift.id])
        volunteer_id = result.volunteer.id
        assignment_id = result.assignments[0].id
        shift_id = shift.id
        result.volunteer.guardian_document = PDF
        result.volunteer.guardian_document_digest = hashlib.sha256(PDF).hexdigest()
        result.volunteer.guardian_approved_at = utcnow()
        db.commit()
        token = re.search(
            r"/email-bestaetigen/([\w-]+)", result.verification_message.body
        )[1]
        assert verify_email_token(db, token) is not None
        assert result.volunteer.checkin_block
        approve_participation(db, result.volunteer, actor="manager")
        original_review = result.volunteer.guardian_review_key
    url = f"/admin/ehrenamtliche/{volunteer_id}/einwilligung"
    assert (
        client.post(
            f"/admin/check-in/{assignment_id}", headers=checkin, follow_redirects=False
        ).status_code
        == 303
    )
    with factory() as db:
        volunteer = db.get(Volunteer, volunteer_id)
        update_registration(db, volunteer, replace(data, phone="01012345"), [shift_id])
        assert volunteer.guardian_approved_at is not None
        corrected = replace(data, last_name="Korrigiert")
        update_registration(db, volunteer, corrected, [shift_id])
        assert volunteer.guardian_approved_at is None
        fresh_key = volunteer.guardian_review_key
        with pytest.raises(RegistrationError, match="Veranstaltungsteam"):
            update_registration(
                db,
                volunteer,
                replace(corrected, birth_date=date(1990, 1, 1)),
                [shift_id],
            )

    assert (
        client.post(
            url + "/freigeben", headers=manager, data={"review_key": original_review}
        ).status_code
        == 409
    )
    adult_review = {"review_key": fresh_key, "birth_date": "1990-01-01"}
    assert (
        client.post(
            url + "/geburtsdatum", headers=checkin, data=adult_review
        ).status_code
        == 403
    )
    assert (
        client.post(
            url + "/geburtsdatum",
            headers=manager,
            data=adult_review,
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert client.get(url + "/dokument", headers=manager).content == PDF
    with factory() as db:
        volunteer = db.get(Volunteer, volunteer_id)
        assert volunteer.age_group == AgeGroup.adult
        assert volunteer.birth_date_verified
        update_registration(db, volunteer, corrected, [shift_id])
        assert volunteer.age_group == AgeGroup.age_16_17
        assert not volunteer.birth_date_verified
        assert volunteer.guardian_approved_at is None
        assert volunteer.assignments[0].checkin.checked_in_at is not None
        assert volunteer.assignments[0].assignment_status == AssignmentStatus.checked_in


def test_manager_creating_a_minor_requests_the_document_with_the_mail_rule(
    permission_app,
):
    client, factory = permission_app
    with factory() as db:
        event, _, _ = make_event_and_shifts(db)
        event_id = event.id
    response = client.post(
        "/admin/ehrenamtliche/neu",
        headers=_role_header("Volunteer.Manager"),
        data={
            "event_id": event_id,
            "first_name": "Test",
            "last_name": "Person",
            "email": "test@example.invalid",
            "age_group": "age_16_17",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    with factory() as db:
        message = db.scalars(select(OutboxMessage)).one()
        assert message.kind == "guardian_consent"
        assert message.recipient_email == "test@example.invalid"
        assert message.sent_at is None


def test_blank_form_permissions_and_queued_version(permission_app):
    from app.services.mail_templates import queue_templated_mail

    client, factory = permission_app
    url = "/admin/einstellungen/mail-templates/guardian_consent/blankoformular"
    manager, admin, checkin = map(
        _role_header, ["Volunteer.Manager", "Volunteer.Admin", "Volunteer.CheckIn"]
    )
    blank = PDF.replace(b"/Catalog", b"/BlankForm")
    files = {"document": ("organisation.pdf", blank, "application/pdf")}
    with factory() as db:
        volunteer_id, _ = minor_registration(db, "form")
        volunteer = db.get(Volunteer, volunteer_id)
        volunteer.guardian_document = PDF
        old = queue_templated_mail(db, volunteer, "guardian_consent")
        db.commit()
        old_id = old.id
        assert old.blank_guardian_form is None
    assert client.get(url, headers=manager).status_code == 404
    assert client.post(url, headers=checkin, files=files).status_code == 403
    assert (
        client.post(
            url, headers=manager, files={"document": ("bad.pdf", b"no pdf")}
        ).status_code
        == 422
    )
    assert (
        client.post(
            url,
            headers=manager,
            files={"document": ("large.pdf", b"x" * (1024 * 1024 + 1))},
        ).status_code
        == 413
    )
    assert (
        client.post(
            url, headers=manager, files=files, follow_redirects=False
        ).status_code
        == 303
    )
    assert client.get(url, headers=checkin).status_code == 403
    download = client.get(url, headers=admin)
    assert download.content == blank
    assert "attachment" in download.headers["Content-Disposition"]
    with factory() as db:
        volunteer = db.get(Volunteer, volunteer_id)
        assert db.get(OutboxMessage, old_id).blank_guardian_form is None
        new = queue_templated_mail(db, volunteer, "guardian_consent")
        normal = queue_templated_mail(db, volunteer, "email_verification")
        db.commit()
        assert new.blank_guardian_form == blank
        assert normal.blank_guardian_form is None
        new_id = new.id
    assert (
        client.post(
            url, headers=admin, data={"remove": "true"}, follow_redirects=False
        ).status_code
        == 303
    )
    with factory() as db:
        volunteer = db.get(Volunteer, volunteer_id)
        assert db.get(OutboxMessage, new_id).blank_guardian_form == blank
        assert (
            queue_templated_mail(db, volunteer, "guardian_consent").blank_guardian_form
            is None
        )
        assert volunteer.guardian_document == PDF
        anonymize_volunteer(db, volunteer)
        assert db.get(OutboxMessage, new_id).blank_guardian_form is None
