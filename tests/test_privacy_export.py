import json
from html.parser import HTMLParser

import pytest

from app.models import AuditLog, CheckIn, Event, OutboxMessage, ShiftAssignment
from tests.test_admin_workflows import build_shift, volunteer_for
from tests.test_legal_settings import _role_header, legal_app  # noqa: F401

PATH = "/admin/datenschutz/auskunft"
ADMIN = _role_header("Volunteer.Admin")


class PreviewText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.in_report = False
        self.report = ""

    def handle_starttag(self, tag, attrs):
        if tag == "textarea" and dict(attrs).get("id") == "report":
            self.in_report = True

    def handle_endtag(self, tag):
        if tag == "textarea":
            self.in_report = False

    def handle_data(self, data):
        if self.in_report:
            self.report += data


@pytest.fixture
def export_case(legal_app):  # noqa: F811
    client, factory = legal_app
    with factory() as db:
        event, shift = build_shift(db)
        later = Event(name="Zeltabbau", slug="zeltabbau")
        person = volunteer_for(db, event, 1)
        again = volunteer_for(db, later, 1)
        other = volunteer_for(db, event, 2)
        person.internal_note = "Intern eingetragene Schichtpräferenz"
        other.internal_note = "Notiz zur anderen Person"
        assignment = ShiftAssignment(volunteer=person, shift=shift)
        db.add(CheckIn(assignment=assignment, note="Pünktlich eingetroffen"))
        db.add(
            OutboxMessage(
                volunteer_id=person.id,
                kind="edit",
                subject="Bestätigung",
                body="Danke! https://app.example.invalid/anmeldung/ONLY-SECRET/bearbeiten",
            )
        )
        db.add(
            AuditLog(
                action="volunteer.updated",
                entity_type="volunteer",
                entity_id=str(person.id),
                metadata_json=json.dumps(
                    {
                        "reason": "Fiktiver Hinweis",
                        "token": "ONLY-SECRET",
                        "x": {"password": "ONLY-SECRET"},
                    }
                ),
            )
        )
        db.commit()
        return (
            client,
            person.email,
            [f"anmeldung-{v.id}" for v in (person, again, other)],
        )


def test_select_review_and_download_only_attributed_data(export_case):
    client, email, (first, second, unrelated) = export_case
    lookup = client.post(
        PATH + "/suche", data={"addresses": email.upper()}, headers=ADMIN
    )
    assert lookup.status_code == 200
    assert (
        first in lookup.text and second in lookup.text and unrelated not in lookup.text
    )
    data = {"addresses": email, "selected": [first, second], "identity_checked": "true"}
    preview = client.post(PATH + "/vorschau", data=data, headers=ADMIN)
    assert preview.status_code == 200
    assert preview.headers["cache-control"] == "no-store"
    assert preview.headers["referrer-policy"] == "same-origin"
    parser = PreviewText()
    parser.feed(preview.text)
    report = parser.report
    assert "Zeltabbau" in report and "Schicht · Info" in report
    assert "Intern eingetragene Schichtpräferenz" in report
    assert "Pünktlich eingetroffen" in report
    assert "Fiktiver Hinweis" in report and "Danke!" in report
    assert (
        "ONLY-SECRET" not in preview.text
        and "Notiz zur anderen Person" not in preview.text
    )
    redacted = report.replace("Intern eingetragene Schichtpräferenz", "Geprüfte Notiz")
    response = client.post(
        PATH + "/download",
        headers=ADMIN,
        data={
            "report": redacted,
            "supplement": "Ansprechstelle Beispielverein",
            "reviewed": "true",
        },
    )
    assert response.status_code == 200
    assert response.headers["content-disposition"].startswith("attachment;")
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["content-type"].startswith("text/plain")
    assert (
        "Geprüfte Notiz" in response.text and "Intern eingetragene" not in response.text
    )
    assert "Ansprechstelle Beispielverein" in response.text


def test_search_attribution_review_and_empty_result(export_case):
    client, email, (first, _, unrelated) = export_case
    assert (
        client.post(
            PATH + "/suche",
            headers=ADMIN,
            data={"addresses": "niemand@example.invalid"},
        ).status_code
        == 200
    )
    unknown = client.post(
        PATH + "/suche", headers=ADMIN, data={"addresses": "niemand@example.invalid"}
    )
    assert "externen Ablagen" in unknown.text
    for data in [
        {"addresses": email, "selected": first},
        {"addresses": email, "selected": unrelated, "identity_checked": True},
    ]:
        response = client.post(PATH + "/vorschau", headers=ADMIN, data=data)
        assert response.status_code == 422
        assert 'id="report"' not in response.text
    assert (
        client.post(
            PATH + "/download", headers=ADMIN, data={"report": "Ungeprüft"}
        ).status_code
        == 422
    )


@pytest.mark.parametrize("role", ["Volunteer.Manager", "Volunteer.CheckIn"])
def test_exports_require_administration(export_case, role):
    client, email, _ = export_case
    headers = _role_header(role)
    assert client.get(PATH, headers=headers).status_code == 403
    for operation in ("suche", "vorschau", "download"):
        response = client.post(
            PATH + "/" + operation,
            headers=headers,
            data={"addresses": email, "report": "Test", "reviewed": True},
        )
        assert response.status_code == 403
