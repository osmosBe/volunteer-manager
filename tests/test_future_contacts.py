from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier

import pytest
from sqlalchemy import func, select

from app.models import Event, FutureContact, OutboxMessage, Volunteer
from app.models.core import utcnow
from app.models.future_contact import ContactSubmission
from app.services.contact_mail import queue_contact_mail
from app.services.contact_schedule import configure, process_contact_schedule
from app.services.future_contacts import (
    CONSENT_TEXT,
    contact_ids_losing_source,
    contact_policy,
    contact_url,
    grant_from_registration,
    reassign_contact_sources,
    withdraw_address,
)
from app.services.mail_delivery import (
    MailDeliveryError,
    _reserve_delivery,
    send_outbox_message,
    set_outbox_transport,
)
from app.services.registrations import (
    issue_email_verification_token,
    verify_email_token,
)
from tests.test_mail_delivery import build_mail_database
from tests.test_outbox_transports import graph
from tests.test_permission_routes import _role_header, permission_app

# Reuse the local Graph transport and EasyAuth test harness.
__all__ = ["graph", "permission_app"]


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


def contact(db, email):
    c = FutureContact(
        email=email, consent_text=CONSENT_TEXT, consented_at=utcnow(), renewed=True
    )
    db.add(c)
    db.flush()
    return c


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


def test_manager_preview_auth_rate_and_replay(permission_app, graph):
    client, sessions = permission_app
    mgr, admin = _role_header("Volunteer.Manager"), _role_header("Volunteer.Admin")
    path = "/admin/wiederkontakt"
    rate_path = "/admin/datenschutz/wiederkontakt/versandlimit"
    requests, responses = graph
    with sessions() as db:
        c1, c2 = contact(db, "a@example.org"), contact(db, "b@example.org")
        ids = [str(c1.id), str(c2.id)]
        set_outbox_transport(db, "graph")
        db.commit()
    assert (
        client.post(rate_path, headers=mgr, data={"count": 1, "minutes": 5}).status_code
        == 403
    )
    assert (
        client.post(
            rate_path, headers=admin, data={"count": 1, "minutes": 5}
        ).status_code
        == 200
    )
    assert (
        client.get(path, headers=_role_header("Volunteer.CheckIn")).status_code == 403
    )
    data = {
        "selected": ids,
        "subject": "Neue Einsätze",
        "body": "Info <script> nur Text",
    }
    p = client.post(path + "/vorschau", headers=mgr, data=data)
    assert p.status_code == 200 and "2 Empfänger:innen" in p.text
    assert "&lt;script&gt;" in p.text and not requests
    responses.append(202)
    cookie = client.cookies.get("session")
    p = client.post(path + "/senden", headers=mgr, data=data)
    assert p.status_code == 200 and len(requests) == 1
    with sessions() as db:
        rows = db.scalars(
            select(OutboxMessage)
            .where(OutboxMessage.kind == "future_opportunity")
            .order_by(OutboxMessage.id)
        ).all()
        assert len(rows) == 2 and rows[0].sent_at and rows[1].sent_at is None
        with pytest.raises(MailDeliveryError, match="Versandlimit"):
            send_outbox_message(db, rows[1])
        stamp = db.scalars(select(ContactSubmission)).one()
        stamp.reserved_at = utcnow() - timedelta(minutes=5)
        db.commit()
        responses.append(202)
        send_outbox_message(db, rows[1])
    replay = client.post(
        path + "/senden", headers={**mgr, "Cookie": f"session={cookie}"}, data=data
    )
    assert replay.status_code in {200, 409}
    with sessions() as db:
        assert db.scalar(select(func.count()).select_from(OutboxMessage)) == 2
    assert len(requests) == 2


def test_reminder_requires_explicit_post_and_survives_event_erasure(permission_app):
    client, sessions = permission_app
    with sessions() as db:
        v = volunteer(db, "consent@example.invalid", "sample")
        v.email_verified_at = utcnow()
        grant_from_registration(db, v)
        c = db.scalars(select(FutureContact)).one()
        configure(db, "automatic", 30, 7, "")
        c.consented_at = utcnow() - timedelta(days=25)
        db.commit()
        process_contact_schedule(db)
        process_contact_schedule(db)
        msg = db.scalars(select(OutboxMessage)).one()
        assert msg.kind == "contact_renewal"
        path = "/" + contact_url(db, c, "verlaengern").split("/", 3)[3]
        withdraw = "/" + contact_url(db, c, "widerrufen").split("/", 3)[3]
        assert path in msg.body and withdraw in msg.body
        vid = v.id
    peek = client.get(path)
    assert peek.status_code == 200 and peek.headers["Cache-Control"] == "no-store"
    with sessions() as db:
        assert not db.scalars(select(FutureContact)).one().renewed
    assert client.post(path).status_code == 200
    assert client.post(path).status_code == 404
    with sessions() as db:
        c = db.scalars(select(FutureContact)).one()
        assert c.renewed and c.source_volunteer_id is None and not c.reminded_at
        db.delete(db.get(Volunteer, vid))
        db.commit()
        assert (
            db.scalars(select(FutureContact)).one().email == "consent@example.invalid"
        )
    assert client.get(withdraw).status_code == 200
    assert client.post(withdraw).status_code == 200
    assert client.get(withdraw).status_code == 404


@pytest.fixture
def rate_sessions(tmp_path):
    import os
    from uuid import uuid4

    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.schema import CreateSchema, DropSchema

    from app.database.base import Base
    from app.database.session import create_database_engine

    url = os.getenv("POSTGRES_TEST_URL")
    if not url:
        yield build_mail_database(tmp_path)
        return
    engine = create_database_engine(url)
    schema = f"contact_test_{uuid4().hex}"
    try:
        with engine.begin() as conn:
            conn.execute(CreateSchema(schema))
        isolated = engine.execution_options(schema_translate_map={None: schema})
        Base.metadata.create_all(isolated)
        yield sessionmaker(bind=isolated)
    finally:
        with engine.begin() as conn:
            conn.execute(DropSchema(schema, cascade=True, if_exists=True))
        engine.dispose()


def test_concurrent_reservations_consume_one_rate_slot(rate_sessions):
    sessions = rate_sessions
    with sessions() as db:
        policy = contact_policy(db)
        policy.rate_count, policy.rate_minutes = 1, 10
        ids = [
            queue_contact_mail(
                db,
                contact(db, f"fixture{i}@example.invalid"),
                "future_opportunity",
                {"opportunity_subject": "Hi", "opportunity_text": "Demo"},
            ).id
            for i in range(2)
        ]
        db.commit()
    gate = Barrier(2)

    def reserve(mid):
        with sessions() as db:
            gate.wait(timeout=10)
            try:
                msg = db.get(OutboxMessage, mid)
                _reserve_delivery(
                    db,
                    mid,
                    "smtp",
                    automatic_only=True,
                    contact_key=msg.contact_mail_key,
                    recipient=msg.recipient_email,
                )
                return True
            except MailDeliveryError as exc:
                assert "Versandlimit" in str(exc)
                return False

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(reserve, ids)) == [False, True]


def test_optout_during_smtp_setup_blocks_actual_handoff(tmp_path, monkeypatch):
    from app.models import SMTPConfiguration

    sessions = build_mail_database(tmp_path)
    email = "privacy@example.invalid"

    class WithdrawAtConnection:
        def __init__(self, *args, **kwargs):
            with sessions() as other:
                withdraw_address(other, email)
                # Reuse both SQLite row IDs and the same recipient. A prepared
                # message from the old consent still must never be submitted.
                replacement = queue_contact_mail(
                    other,
                    contact(other, email),
                    "future_opportunity",
                    {"opportunity_subject": "New", "opportunity_text": "Again"},
                )
                assert replacement.id == prepared_id
                other.commit()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def send_message(self, msg):
            pytest.fail("A withdrawn address must never reach the transport")

    monkeypatch.setattr("smtplib.SMTP", WithdrawAtConnection)
    with sessions() as db:
        policy = contact_policy(db)
        policy.rate_count, policy.rate_minutes = 1, 10
        db.add(
            SMTPConfiguration(
                enabled=True,
                host="local.invalid",
                from_email="demo@example.invalid",
                use_ssl=False,
                use_starttls=False,
            )
        )
        msg = queue_contact_mail(
            db,
            contact(db, email),
            "future_opportunity",
            {"opportunity_subject": "Hi", "opportunity_text": "Demo"},
        )
        db.commit()
        prepared_id = msg.id
        with pytest.raises(MailDeliveryError, match="widerrufen"):
            send_outbox_message(db, msg)
        replacement = db.get(OutboxMessage, prepared_id, populate_existing=True)
        assert replacement.subject == "New" and replacement.attempted_at is None


def test_policy_preview_confirmation_and_explicit_deletion_audit(permission_app):
    from app.models import AuditLog

    client, sessions = permission_app
    mgr, admin = _role_header("Volunteer.Manager"), _role_header("Volunteer.Admin")
    path = "/admin/datenschutz/wiederkontakt"
    data = {"mode": "confirm", "duration": 10, "lead": 2, "email": "board@example.org"}
    with sessions() as db:
        expired = contact(db, "expired@example.org")
        expired.consented_at = utcnow() - timedelta(days=11)
        blocked = contact(db, "uncertain@example.org")
        blocked.consented_at = utcnow() - timedelta(days=12)
        db.add(
            OutboxMessage(
                kind="future_opportunity",
                subject="Local",
                body="Fixture",
                future_contact_id=blocked.id,
                delivery_mode="automatic",
                attempted_at=utcnow(),
            )
        )
        db.commit()
    assert (
        client.post(path + "/regel/vorschau", headers=mgr, data=data).status_code == 403
    )
    preview = client.post(path + "/regel/vorschau", headers=admin, data=data)
    assert preview.status_code == 200 and "expired@example.org" in preview.text
    with sessions() as db:
        assert contact_policy(db).mode == "disabled"
        assert not db.scalars(
            select(OutboxMessage).where(OutboxMessage.kind == "privacy_approval")
        ).first()
    assert client.post(path + "/regel", headers=admin, data=data).status_code == 200
    with sessions() as db:
        process_contact_schedule(db)
        process_contact_schedule(db)
        notification = db.scalars(
            select(OutboxMessage).where(OutboxMessage.kind == "privacy_approval")
        ).one()
        assert notification.recipient_email == "board@example.org"
        assert (
            path in notification.body and "expired@example.org" not in notification.body
        )
    page = client.get(path, headers=mgr)
    assert page.status_code == 200 and "uncertain@example.org" in page.text
    import re

    signature = re.search(r'name="expected" value="([a-f0-9]+)"', page.text)[1]
    stale = client.post(path + "/loeschen", headers=mgr, data={"expected": "0" * 64})
    assert stale.status_code == 409
    assert (
        client.post(
            path + "/loeschen", headers=mgr, data={"expected": signature}
        ).status_code
        == 200
    )
    with sessions() as db:
        assert db.scalars(select(FutureContact)).one().email == "uncertain@example.org"
        log = db.scalars(
            select(AuditLog).where(AuditLog.action == "privacy.deleted")
        ).one()
        assert log.actor_user_id == "manager"
        assert "expired@example.org" not in log.metadata_json
        assert '"future_contacts": 1' in log.metadata_json


def test_repeated_auto_expiry_avoids_existing_outbox_and_personal_audit(tmp_path):
    from app.models import AuditLog
    from tests.test_mail_delivery import add_message

    with build_mail_database(tmp_path)() as db:
        unrelated = add_message(db)
        c = contact(db, "expire@example.org")
        c.consented_at = utcnow() - timedelta(days=12)
        configure(db, "automatic", 10, 2, "")
        process_contact_schedule(db)
        process_contact_schedule(db)
        assert not db.scalar(select(FutureContact))
        assert not unrelated.sent_at and not unrelated.attempted_at
        rows = db.scalars(
            select(AuditLog).where(AuditLog.action == "privacy.deleted")
        ).all()
        assert len(rows) == 1 and rows[0].actor_user_id == "automatic"
        assert "expire@example.org" not in rows[0].metadata_json


def test_editor_button_and_logo_render_for_separate_contact(tmp_path):
    from app.services.mail_templates import get_mail_template

    with build_mail_database(tmp_path)() as db:
        c = contact(db, "html@example.org")
        t = get_mail_template(db, "future_opportunity")
        t.body_template = (
            "[[logo]]\n{opportunity_text}\n[[button|Widerrufen|{withdrawal_url}]]"
        )
        m = queue_contact_mail(
            db,
            c,
            "future_opportunity",
            {"opportunity_subject": "News", "opportunity_text": "<Team> & <Einsatz>"},
        )
        assert "/branding/logo" in m.html_body and "&lt;Team&gt;" in m.html_body
        url = contact_url(db, c, "widerrufen")
        assert url in m.body and url in m.html_body


def test_slow_setup_rechecks_quota_immediately_before_submission(tmp_path, monkeypatch):
    from app.models import SMTPConfiguration

    sessions = build_mail_database(tmp_path)

    class SlowSetup:
        def __init__(self, *args, **kwargs):
            with sessions() as other:
                initial = other.scalars(select(ContactSubmission)).one()
                initial.reserved_at = utcnow() - timedelta(days=1)
                other.add(ContactSubmission(reserved_at=utcnow()))
                other.commit()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def send_message(self, msg):
            pytest.fail("A slow connection must not bypass the real handoff window")

    monkeypatch.setattr("smtplib.SMTP", SlowSetup)
    with sessions() as db:
        policy = contact_policy(db)
        policy.rate_count, policy.rate_minutes = 1, 10
        db.add(
            SMTPConfiguration(
                enabled=True,
                host="local.invalid",
                from_email="demo@example.org",
                use_ssl=False,
                use_starttls=False,
            )
        )
        msg = queue_contact_mail(
            db,
            contact(db, "fixture@example.org"),
            "future_opportunity",
            {"opportunity_subject": "Hi", "opportunity_text": "Demo"},
        )
        db.commit()
        with pytest.raises(MailDeliveryError, match="Versandlimit"):
            send_outbox_message(db, msg)
        assert not msg.attempted_at and not msg.sent_at


def test_reminders_across_pages_and_setting_changes(tmp_path, graph):
    sessions = build_mail_database(tmp_path)
    requests, responses = graph
    with sessions() as db:
        policy = contact_policy(db)
        set_outbox_transport(db, "graph")
        configure(db, "automatic", 10, 2, "")
        for i in range(31):
            c = contact(db, f"reminder-{i}@example.org")
            c.consented_at = utcnow() - timedelta(days=9)
        db.commit()
        responses.extend([202] * 31)
        process_contact_schedule(db)
        assert len(requests) == 31
        c = db.scalar(select(FutureContact).order_by(FutureContact.id))
        link = contact_url(db, c, "verlaengern")
        configure(db, "confirm", 10, 3, "review@example.org")
        process_contact_schedule(db)
        assert policy.mode == "confirm"
        assert contact_url(db, c, "verlaengern") == link
        assert len(requests) == 31
        assert db.scalar(select(func.count()).select_from(OutboxMessage)) == 31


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


def test_large_audience_preview_and_send_keep_exact_selected_contacts(permission_app):
    import re

    client, sessions = permission_app
    mgr = _role_header("Volunteer.Manager")
    path = "/admin/wiederkontakt"
    data = {"subject": "Test", "body": "Fiktive Aussendung"}
    with sessions.begin() as db:
        policy = contact_policy(db)
        policy.rate_count, policy.rate_minutes = 2, 60
        rows = [
            FutureContact(
                email=f"bulk-{n}@example.invalid",
                consent_text=CONSENT_TEXT,
                consented_at=utcnow(),
                renewed=True,
            )
            for n in range(1004)
        ]
        db.add_all(rows)
        db.flush()
        ids = [row.id for row in rows]
    assert client.post(path + "/vorschau", headers=mgr, data=data).status_code == 422
    selected_ids = ",".join(str(i) for i in ids)

    def preview(value):
        # One form field even when the recipient count is above Starlette's
        # default multipart field limit. Blank and mixed selections fail closed.
        return client.post(
            path + "/vorschau",
            headers=mgr,
            files={
                **{name: (None, text) for name, text in data.items()},
                "selected_ids": (None, value),
            },
        )

    for name in ("selected_ids", "selected"):
        for invalid in ("0", str(2**63)):
            rejected = client.post(
                path + "/vorschau", headers=mgr, data={**data, name: invalid}
            )
            assert rejected.status_code == 422
    assert preview("1,invalid").status_code == 422
    assert (
        client.post(
            path + "/vorschau",
            headers=mgr,
            data={**data, "selected_ids": selected_ids, "selected": ids[0]},
        ).status_code
        == 422
    )
    page = preview(selected_ids)
    assert page.status_code == 200 and "1004 Empfänger:innen" in page.text

    def rendered_ids(html):
        return re.search(r'name="selected_ids" value="([0-9,]+)"', html)[1]

    reviewed = rendered_ids(page.text)
    assert reviewed == selected_ids and 'name="selected"' not in page.text
    with sessions.begin() as db:
        db.delete(db.get(FutureContact, ids[-1]))
    assert (
        client.post(
            path + "/senden", headers=mgr, data={**data, "selected_ids": reviewed}
        ).status_code
        == 409
    )
    with sessions() as db:
        assert not db.scalar(select(OutboxMessage))
    # A new opt-in after preview is outside the operator's reviewed snapshot.
    page = preview(",".join(str(i) for i in ids[:-1]))
    assert page.status_code == 200
    with sessions.begin() as db:
        late = contact(db, "late@example.invalid")
        late_id = late.id
    response = client.post(
        path + "/senden",
        headers=mgr,
        data={**data, "selected_ids": rendered_ids(page.text)},
    )
    assert response.status_code == 200
    with sessions() as db:
        recipients = set(db.scalars(select(OutboxMessage.future_contact_id)))
        assert recipients == set(ids[:-1]) and late_id not in recipients
        assert not db.scalar(
            select(OutboxMessage.id).where(OutboxMessage.attempted_at.is_not(None))
        )


def test_select_all_clear_and_individual_change_in_browser(permission_app, tmp_path):
    import os
    import subprocess

    browser = os.environ.get("FORM_TEST_BROWSER")
    if not browser:
        pytest.skip("Set FORM_TEST_BROWSER to run the native selection test.")
    client, sessions = permission_app
    with sessions.begin() as db:
        ids = [contact(db, f"choice-{i}@example.invalid").id for i in range(3)]
    page = client.get("/admin/wiederkontakt", headers=_role_header("Volunteer.Manager"))
    script = "/static/js/contact-selection.js"
    assert script in page.text
    js = client.get(script)
    assert js.status_code == 200
    html = page.text.replace(
        f'<script defer src="{script}"></script>', f"<script>{js.text}</script>"
    )
    html = html.replace(
        "</body>",
        """<output id="tested"></output><script>
    const group=document.querySelector('[data-contact-selection]');
    const check=()=>new FormData(group.form).get('selected_ids');
    const subject=group.form.elements.subject;
    subject.value='Entwurf bleibt';
    const initial=check();
    group.querySelector('[data-select-all]').click();
    const all=check();
    group.querySelector('[name=selected]').click();
    const some=check();
    group.querySelector('[data-clear-all]').click();
    document.querySelector('#tested').textContent =
      [initial,all,some,check(),subject.value,group.querySelector('output').value].join(';');
    </script></body>""",
    )
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Event as Signal
    from threading import Thread

    observed = []
    done = Signal()
    document = html.replace(
        "</body>",
        "<script>fetch('/result', {method:'POST', "
        "body:document.querySelector('#tested').textContent})</script></body>",
    ).encode()

    class Capture(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path != "/":
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(document)

        def do_POST(self):
            observed.append(
                self.rfile.read(int(self.headers["Content-Length"])).decode()
            )
            self.send_response(204)
            self.end_headers()
            done.set()

    with ThreadingHTTPServer(("127.0.0.1", 0), Capture) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            with subprocess.Popen(
                [
                    browser,
                    "--headless",
                    "--disable-gpu",
                    "--no-sandbox",
                    "--disable-background-networking",
                    "--no-first-run",
                    "--no-default-browser-check",
                    f"--user-data-dir={tmp_path/'profile'}",
                    f"http://127.0.0.1:{server.server_port}/",
                ]
            ) as process:
                try:
                    assert done.wait(90), "Browser sent no selection result"
                finally:
                    process.terminate()
        finally:
            server.shutdown()
            thread.join()
    full = ",".join(str(i) for i in ids)
    remaining = ",".join(str(i) for i in ids[1:])
    assert observed == [f";{full};{remaining};;Entwurf bleibt;0 von 3 ausgewählt"]
