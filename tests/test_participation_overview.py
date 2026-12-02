from html.parser import HTMLParser

import pytest

from app.models import (
    AgeGroup,
    AssignmentStatus,
    Event,
    EventStatus,
    ShiftAssignment,
    VolunteerStatus,
)
from app.models.core import utcnow
from tests.test_admin_workflows import build_shift, volunteer_for
from tests.test_legal_settings import _role_header, legal_app  # noqa: F401

PATH = "/admin/ehrenamtliche"


class OverviewRows(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.forms = {}
        self.rows = {}
        self.form = None
        self.row = None
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "form":
            assert self.form is None, "A row action must not nest inside the bulk form"
            self.form = attributes.get("action", "")
            self.forms[attributes.get("id", self.form)] = self.form
        elif tag == "article":
            self.row = self.rows.setdefault(
                attributes["aria-labelledby"], {"copy": [], "action": None}
            )
        elif tag == "button" and self.row is not None:
            self.row["action"] = self.forms[attributes["form"]]

    def handle_data(self, data):
        if self.row is not None:
            self.row["copy"].append(data.strip())

    def handle_endtag(self, tag):
        if tag == "form":
            self.form = None
        elif tag == "article":
            self.row = None


@pytest.mark.parametrize("role", ["Volunteer.Manager", "Volunteer.Admin"])
def test_overview_distinguishes_participation_and_email_and_u18(
    legal_app,  # noqa: F811
    role,
):
    client, factory = legal_app
    now = utcnow()
    with factory() as db:
        event, shift = build_shift(db)
        event.name = "Fiktiver Aktionstag"
        ready, waiting, done, historical = [
            volunteer_for(db, event, n) for n in range(4)
        ]
        for volunteer in (ready, waiting, done):
            volunteer.participation_source = "public"
            volunteer.participation_requested_at = now
            db.add(
                ShiftAssignment(
                    volunteer=volunteer,
                    shift=shift,
                    assignment_status=AssignmentStatus.confirmed,
                )
            )
        ready.email_verified_at = done.email_verified_at = now
        done.participation_confirmed_at = now
        waiting.age_group = AgeGroup.age_16_17
        db.commit()
        ready_id, waiting_id, done_id, historical_id = [
            v.id for v in (ready, waiting, done, historical)
        ]

    headers = _role_header(role)
    page = client.get(PATH, headers=headers)
    assert page.status_code == 200
    rows = OverviewRows(page.text).rows
    ready_row = rows[f"registration-{ready_id}"]
    assert ready_row["action"] == f"{PATH}/{ready_id}/teilnahme-bestaetigen"
    assert "Fiktiver Aktionstag" in ready_row["copy"]
    assert "E-Mail bestätigt" in ready_row["copy"]
    assert "Status: Eingegangen" in ready_row["copy"]
    waiting_row = rows[f"registration-{waiting_id}"]
    assert waiting_row["action"] is None
    assert "U18" in waiting_row["copy"] and "Dokument fehlt" in waiting_row["copy"]
    assert "E-Mail-Bestätigung offen" in waiting_row["copy"]
    done_row = rows[f"registration-{done_id}"]
    assert done_row["action"] is None and "Teilnahme fix bestätigt" in done_row["copy"]
    historical_copy = rows[f"registration-{historical_id}"]["copy"]
    assert "Bestand · Teilnahme bisher nicht gesondert bestätigt" in historical_copy
    assert "Teilnahme fix bestätigt" not in historical_copy
    confirmed = client.get(
        PATH, params={"participation_status": "confirmed"}, headers=headers
    )
    assert set(OverviewRows(confirmed.text).rows) == {f"registration-{done_id}"}
    requests = client.get(
        PATH, params={"participation_status": "requested"}, headers=headers
    )
    assert set(OverviewRows(requests.text).rows) == {
        f"registration-{ready_id}",
        f"registration-{waiting_id}",
    }
    assert (
        client.get(
            PATH, params={"participation_status": "unknown"}, headers=headers
        ).status_code
        == 422
    )
    detail = client.get(f"{PATH}/{ready_id}", headers=headers)
    assert f'action="{ready_row["action"]}"' in detail.text


def test_current_filters_exclude_inactive_registrations_and_withdrawn_shifts(
    legal_app,  # noqa: F811
):
    client, factory = legal_app
    now = utcnow()
    with factory() as db:
        event, shift = build_shift(db)
        event.status = EventStatus.registration_closed
        inactive_event = Event(
            name="Altes Event", slug="archived", status=EventStatus.archived
        )
        row_for = {}
        for confirmed in (False, True):
            for case in (
                "active",
                "blocked",
                "archived",
                "deleted_operational_data",
                "rejected",
                "anonymized",
                "old-event",
                "cancelled",
            ):
                person = volunteer_for(
                    db, inactive_event if case == "old-event" else event, len(row_for)
                )
                person.participation_requested_at = now
                person.participation_source = "admin"
                person.participation_confirmed_at = now if confirmed else None
                if case in {
                    "blocked",
                    "archived",
                    "deleted_operational_data",
                    "rejected",
                }:
                    person.status = VolunteerStatus(case)
                elif case == "anonymized":
                    person.anonymized_at = now
                elif case == "cancelled":
                    person.participation_source = "public"
                    db.add(
                        ShiftAssignment(
                            volunteer=person,
                            shift=shift,
                            assignment_status=AssignmentStatus.cancelled,
                        )
                    )
                db.flush()
                row_for[confirmed, case] = f"registration-{person.id}"
        db.commit()

    headers = _role_header("Volunteer.Manager")
    for status, confirmed in (("requested", False), ("confirmed", True)):
        response = client.get(
            PATH, params={"participation_status": status}, headers=headers
        )
        assert response.status_code == 200
        assert set(OverviewRows(response.text).rows) == {row_for[confirmed, "active"]}

    rows = OverviewRows(client.get(PATH, headers=headers).text).rows
    withdrawn = rows[row_for[False, "cancelled"]]
    assert withdrawn["action"] is None
    assert "Keine aktive Schichtanfrage" in withdrawn["copy"]
    assert "Die Bestätigung der E-Mail-Adresse steht noch aus" not in withdrawn["copy"]
