"""A manager can design the briefing mail, preview it and publish it once."""

from html.parser import HTMLParser

from sqlalchemy import select

from app.models import (
    AssignmentStatus,
    Briefing,
    OutboxMessage,
    ShiftAssignment,
    SMTPConfiguration,
)
from app.models.core import utcnow
from tests.test_admin_workflows import build_shift, volunteer_for
from tests.test_legal_settings import _role_header, legal_app  # noqa: F401
from tests.test_mail_delivery import FakeSMTP

EDITOR = "/admin/einstellungen/mail-templates"


class PublishedForm(HTMLParser):
    """Read the real endpoint and hidden fields offered by the manager interface."""

    def __init__(self, page, action):
        super().__init__()
        self.action = action
        self.inside = False
        self.found = False
        self.fields = {}
        self.feed(page)

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == "form":
            self.inside = values.get("action") == self.action
            self.found |= self.inside
        if tag == "input" and self.inside and values.get("type") == "hidden":
            self.fields[values["name"]] = values.get("value", "")

    def handle_endtag(self, tag):
        if tag == "form":
            self.inside = False


def test_manager_briefing_preview_and_published_template_snapshot(
    legal_app,  # noqa: F811
    monkeypatch,
):
    client, factory = legal_app
    headers = _role_header("Volunteer.Manager")
    monkeypatch.setattr("smtplib.SMTP", FakeSMTP)
    monkeypatch.setattr(FakeSMTP, "sent_messages", [])
    with factory() as db:
        event, shift = build_shift(db)
        volunteer = volunteer_for(db, event, 1)
        volunteer.contact_consent = True
        volunteer.email_verified_at = utcnow()
        volunteer.participation_source = "public"
        volunteer.participation_requested_at = utcnow()
        volunteer.participation_confirmed_at = utcnow()
        db.add(
            ShiftAssignment(
                volunteer=volunteer,
                shift=shift,
                assignment_status=AssignmentStatus.confirmed,
            )
        )
        db.add(
            SMTPConfiguration(
                enabled=True,
                host="smtp.example.invalid",
                port=25,
                from_email="verein@example.invalid",
                use_starttls=False,
                use_ssl=False,
            )
        )
        db.commit()
        address, event_id = volunteer.email, event.id

    editor = client.get(EDITOR, headers=headers)
    assert editor.status_code == 200
    template_path = EDITOR + "/briefing_published"
    assert f'action="{template_path}"' in editor.text
    for placeholder in ("{briefing_title}", "{briefing_text}", "{briefing_version}"):
        assert placeholder in editor.text
    design = {
        "subject_template": "Einsatzinfo {event_name} · {briefing_title}",
        "body_template": (
            "Hallo {first_name},\n[[logo]]\n{briefing_text}\nStand {briefing_version}"
        ),
        "delivery_mode": "automatic",
    }
    preview = client.post(EDITOR + "/vorschau/entwurf", headers=headers, data=design)
    assert preview.status_code == 200 and "Einsatzinfo Beispielfest" in preview.text
    assert "{briefing_text}" not in preview.text and address not in preview.text
    saved = client.post(
        template_path, headers=headers, data=design, follow_redirects=False
    )
    assert saved.status_code == 303
    event_page = f"/admin/veranstaltungen/{event_id}"
    briefings = event_page + "/briefings"
    edit = client.get(event_page + "/bearbeiten", headers=headers)
    assert edit.status_code == 200 and f'href="{briefings}"' in edit.text
    assert "öffentlichen Veranstaltungsseite" in edit.text
    contents = "Treffpunkt <Tor 2>\nEingang am Platz."
    draft = client.post(
        briefings,
        headers=headers,
        data={"title": "Einsatzbeginn", "content": contents},
        follow_redirects=False,
    )
    assert draft.status_code == 303
    with factory() as db:
        item = db.scalars(select(Briefing)).one()
        publish = f"{briefings}/{item.id}/veroeffentlichen"
        version = item.version
        assert db.scalars(select(OutboxMessage)).first() is None
    assert not FakeSMTP.sent_messages
    page = client.get(briefings, headers=headers)
    assert page.status_code == 200
    form = PublishedForm(page.text, publish)
    assert form.found and form.fields["version"] == version
    result = client.post(
        publish, headers=headers, data=form.fields, follow_redirects=False
    )
    assert result.status_code == 303 and result.headers["location"].startswith(
        briefings
    )
    assert len(FakeSMTP.sent_messages) == 1
    sent = FakeSMTP.sent_messages[0]
    assert (
        sent["To"] == address and sent["Subject"] == "Einsatzinfo Test · Einsatzbeginn"
    )
    assert contents in sent.get_body(preferencelist=("plain",)).get_content()
    assert "&lt;Tor 2&gt;" in sent.get_body(preferencelist=("html",)).get_content()

    # Future template changes must preserve the copy that was actually handed off.
    changed = client.post(
        template_path,
        headers=headers,
        data={**design, "subject_template": "Neu {briefing_title}"},
        follow_redirects=False,
    )
    assert changed.status_code == 303
    with factory() as db:
        snapshot = db.scalars(select(OutboxMessage)).one()
        assert snapshot.kind == "briefing_published"
        assert snapshot.sent_at and snapshot.attempted_via == "smtp"
        assert contents in snapshot.body and f"Stand {version}" in snapshot.body
        assert snapshot.subject == str(sent["Subject"])
        message_id = snapshot.id
    outbox = client.get("/admin/outbox", headers=headers)
    assert outbox.status_code == 200 and str(sent["Subject"]) in outbox.text
    assert f'action="/admin/outbox/{message_id}/senden"' not in outbox.text
