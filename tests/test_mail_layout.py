import smtplib

import pytest

from app.models import SMTPConfiguration, Volunteer
from app.services.mail_delivery import send_outbox_message
from app.services.mail_layout import render_mail_body, validate_design
from app.services.mail_templates import get_mail_template, queue_templated_mail
from tests.test_mail_delivery import FakeSMTP, add_message, build_mail_database


@pytest.mark.parametrize(
    "target", ["invalid", "http://example.org", "//example.org", "{first_name}"]
)
def test_button_design_rejects_non_https_or_non_link_placeholder(target):
    with pytest.raises(ValueError):
        validate_design(f"[[button|Bestätigen|{target}]]")


def test_only_template_source_can_insert_elements_and_invalid_links_are_inert(tmp_path):
    with build_mail_database(tmp_path)() as db:
        values = {"first_name": "[[logo]]\n<em>Alex</em>", "edit_url": "invalid"}
        source = "Hallo {first_name}"
        assert render_mail_body(db, source, values) == (
            "Hallo " + values["first_name"],
            None,
        )
        source += "\n[[button|Bearbeiten|{edit_url}]]"
        text, html = render_mail_body(db, source, values)
        assert not any(tag in html for tag in ("<img", "<em>", "<a "))
        assert "&lt;em&gt;Alex&lt;/em&gt;" in html
        assert text.endswith("Bearbeiten")


def styled_snapshot(db):
    existing = add_message(db)
    person = db.get(Volunteer, existing.volunteer_id)
    template = get_mail_template(db, "email_verification")
    template.body_template = (
        "Hallo {first_name}\n[[logo]]\n[[button|Bestätigen|{verification_url}]]"
    )
    url = "https://beispiel.invalid/bestaetigen?a=1&b=2"
    message = queue_templated_mail(db, person, template.key, {"verification_url": url})
    template.body_template = "Spätere Änderung"
    db.commit()
    assert url in message.body
    assert (
        'href="https://beispiel.invalid/bestaetigen?a=1&amp;b=2"' in message.html_body
    )
    return message


def assert_alternatives(email, message):
    assert email.get_content_type() == "multipart/alternative"
    assert (
        email.get_body(preferencelist=("plain",)).get_content().splitlines()
        == message.body.splitlines()
    )
    assert (
        email.get_body(preferencelist=("html",)).get_content().splitlines()
        == message.html_body.splitlines()
    )


def test_styled_smtp_contains_original_text_and_html(tmp_path, monkeypatch):
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    FakeSMTP.sent_messages.clear()
    with build_mail_database(tmp_path)() as db:
        db.add(
            SMTPConfiguration(
                host="relay.invalid",
                port=25,
                use_starttls=False,
                from_email="team@example.org",
                enabled=True,
            )
        )
        message = styled_snapshot(db)
        send_outbox_message(db, message)
        assert_alternatives(FakeSMTP.sent_messages[0], message)
