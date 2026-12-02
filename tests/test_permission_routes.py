import base64
import json
import os
import subprocess
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread

import pytest
from fastapi import Request
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app.config.settings import Settings, get_settings
from app.database.base import Base
from app.database.session import create_database_engine, get_db
from app.main import app
from app.models import AuditLog, MailTemplate, OutboxMessage, SMTPConfiguration
from app.services.mail_links import mail_link_base_url
from app.services.permissions import PermissionRepository, bootstrap_permissions
from tests.test_mail_delivery import FakeSMTP, add_message


def _role_header(role: str) -> dict[str, str]:
    principal = base64.b64encode(
        json.dumps(
            {
                "claims": [
                    {"typ": "oid", "val": f"user-{role}"},
                    {"typ": "name", "val": role},
                    {"typ": "roles", "val": role},
                ]
            }
        ).encode()
    ).decode()
    return {"x-ms-client-principal": principal}


@pytest.fixture
def permission_app(monkeypatch, tmp_path):
    monkeypatch.setenv("AUTH_MODE", "easyauth")
    monkeypatch.setenv("DEBUG", "false")
    get_settings.cache_clear()
    engine = create_database_engine(f"sqlite:///{tmp_path / 'routes.db'}")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    with Session() as db:
        bootstrap_permissions(db)
        db.commit()

    def override_get_db():
        with Session() as db:
            yield db

    app.dependency_overrides[get_db] = override_get_db
    try:
        yield TestClient(app, headers={"Sec-Fetch-Site": "same-origin"}), Session
    finally:
        app.dependency_overrides.clear()
        get_settings.cache_clear()


def test_admin_can_view_add_update_and_remove_mappings_with_audit(permission_app):
    client, Session = permission_app
    headers = _role_header("Volunteer.Admin")

    page = client.get("/admin/permissions", headers=headers)
    assert page.status_code == 200
    assert "Berechtigungen" in page.text
    assert 'value.removeAttribute("pattern")' in page.text
    assert 'value.pattern = type.value === "group"' not in page.text

    additions = [
        ("role", "Volunteer.SecondAdmin"),
        ("group", "485747e8-9fb1-481a-9830-8d7a01c60fed"),
        ("email", "Backup.Admin@Example.Org"),
    ]
    for mapping_type, mapping_value in additions:
        response = client.post(
            "/admin/permissions/admin/mappings",
            headers=headers,
            data={
                "mapping_type": mapping_type,
                "mapping_value": mapping_value,
                "display_label": "Backup",
            },
            follow_redirects=False,
        )
        assert response.status_code == 303

    with Session() as db:
        repository = PermissionRepository(db)
        email_mapping = next(
            item
            for item in repository.list_mappings("admin")
            if item.mapping_type == "email"
        )
        assert email_mapping.mapping_value == "backup.admin@example.org"
        mapping_id = email_mapping.id
        actions = list(db.scalars(select(AuditLog.action)))
        assert actions.count("permission.mapping.add") == 3

    response = client.post(
        f"/admin/permissions/mappings/{mapping_id}",
        headers=headers,
        data={"display_label": "Emergency admin"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    response = client.post(
        f"/admin/permissions/mappings/{mapping_id}/remove",
        headers=headers,
        follow_redirects=False,
    )
    assert response.status_code == 303

    with Session() as db:
        actions = list(db.scalars(select(AuditLog.action)))
        assert "permission.mapping.update" in actions
        assert "permission.mapping.remove" in actions


@pytest.mark.parametrize(
    ("mapping_type", "mapping_value"),
    [
        ("email", "not-an-email"),
        ("group", "not-a-uuid"),
        ("role", ""),
        ("unsupported", "value"),
    ],
)
def test_invalid_mapping_is_rejected_without_database_change(
    permission_app, mapping_type, mapping_value
):
    client, Session = permission_app
    headers = _role_header("Volunteer.Admin")
    with Session() as db:
        before = len(PermissionRepository(db).list_mappings("manager"))

    response = client.post(
        "/admin/permissions/manager/mappings",
        headers=headers,
        data={"mapping_type": mapping_type, "mapping_value": mapping_value},
    )

    assert response.status_code == 422
    assert "alert-danger" in response.text
    with Session() as db:
        assert len(PermissionRepository(db).list_mappings("manager")) == before


def test_duplicate_mapping_is_rejected_without_database_change(permission_app):
    client, Session = permission_app
    headers = _role_header("Volunteer.Admin")

    response = client.post(
        "/admin/permissions/admin/mappings",
        headers=headers,
        data={"mapping_type": "role", "mapping_value": "Volunteer.Admin"},
    )

    assert response.status_code == 422
    with Session() as db:
        assert len(PermissionRepository(db).list_mappings("admin")) == 1


@pytest.mark.parametrize(
    "role", ["Volunteer.Manager", "Volunteer.CheckIn", "Volunteer.Police"]
)
def test_non_admin_permissions_cannot_manage_permission_mappings(permission_app, role):
    client, _ = permission_app
    headers = _role_header(role)

    assert client.get("/admin/permissions", headers=headers).status_code == 403
    assert (
        client.post(
            "/admin/permissions/admin/mappings",
            headers=headers,
            data={"mapping_type": "role", "mapping_value": "Unauthorized"},
        ).status_code
        == 403
    )


def test_every_admin_route_accepts_administration_alone(permission_app):
    _, Session = permission_app
    headers = _role_header("Volunteer.Admin")
    request = Request(
        {
            "type": "http",
            "headers": [(k.encode(), v.encode()) for k, v in headers.items()],
        }
    )
    with Session() as db:
        for route in app.routes:
            if not isinstance(route, APIRoute) or route.path.split("/")[1] != "admin":
                continue
            guards = [
                d.call for d in route.dependant.dependencies if d.name == "admin_user"
            ]
            assert len(guards) == 1, route.path
            assert guards[0](request, db).roles == ["Volunteer.Admin"], route.path


def test_route_permission_matrix(permission_app):
    client, _ = permission_app
    admin = _role_header("Volunteer.Admin")
    manager = _role_header("Volunteer.Manager")
    checkin = _role_header("Volunteer.CheckIn")
    police = _role_header("Volunteer.Police")

    for path in ("/admin/outbox", "/admin/permissions"):
        page = client.get(path, headers=admin)
        assert page.headers["referrer-policy"] == "same-origin"
        assert page.headers["cache-control"] == "no-store"
    assert client.get("/").headers["referrer-policy"] == "no-referrer"

    for path in (
        "/admin",
        "/admin/check-in",
        "/admin/einstellungen/smtp",
        "/admin/branding",
        "/admin/einstellungen/rechtliches",
        "/admin/permissions",
        "/admin/db",
        "/admin/mail",
        "/admin/einstellungen/mail-templates",
        "/admin/outbox",
    ):
        assert client.get(path, headers=admin).status_code == 200, path
    admin_dashboard = client.get("/admin", headers=admin)
    assert admin_dashboard.text.index("app-navbar") < admin_dashboard.text.index(
        "<main"
    )
    assert 'href="/auth/home"' in admin_dashboard.text
    assert 'data-bs-target="#application-navigation"' in admin_dashboard.text
    assert 'aria-controls="application-navigation"' in admin_dashboard.text
    assert 'href="/admin/permissions"' in admin_dashboard.text
    assert 'href="/admin/db"' in admin_dashboard.text
    assert 'href="/admin/branding"' in admin_dashboard.text
    assert 'href="/admin/einstellungen/rechtliches"' in admin_dashboard.text

    manager_dashboard = client.get("/admin", headers=manager)
    assert manager_dashboard.status_code == 200
    assert "/admin/permissions" not in manager_dashboard.text
    assert "/admin/einstellungen/smtp" not in manager_dashboard.text
    assert "/admin/branding" not in manager_dashboard.text
    assert "/admin/einstellungen/rechtliches" not in manager_dashboard.text
    assert "/admin/db" not in manager_dashboard.text
    assert client.get("/admin/check-in", headers=manager).status_code == 200
    for path in (
        "/admin/mail",
        "/admin/einstellungen/smtp",
        "/admin/branding",
        "/admin/einstellungen/rechtliches",
        "/admin/permissions",
        "/admin/db",
    ):
        assert client.get(path, headers=manager).status_code == 403, path

    assert client.get("/admin/check-in", headers=checkin).status_code == 200
    checkin_page = client.get("/admin/check-in", headers=checkin)
    assert 'href="/auth/home"' in checkin_page.text
    assert 'href="/admin/check-in"' in checkin_page.text
    assert 'href="/admin"' not in checkin_page.text
    assert 'href="/admin/ehrenamtliche"' not in checkin_page.text
    assert 'href="/auth/logout"' in checkin_page.text
    for path in ("/admin", "/admin/mail", "/admin/permissions", "/admin/db"):
        assert client.get(path, headers=checkin).status_code == 403, path

    for path in ("/admin", "/admin/check-in", "/admin/mail", "/admin/db"):
        assert client.get(path, headers=police).status_code == 403, path


def test_anonymous_and_unauthorized_navigation_fail_safe(permission_app):
    client, _ = permission_app

    anonymous = client.get("/")
    assert anonymous.status_code == 200
    assert 'class="navbar-brand py-2" href="/"' in anonymous.text
    assert 'class="nav-link public-login-link" href="/auth/login"' in anonymous.text
    assert "Admin-Login" not in anonymous.text
    assert 'href="/auth/logout"' not in anonymous.text

    unauthorized = _role_header("Unknown.ApplicationRole")
    public_page = client.get("/", headers=unauthorized)
    assert 'href="/auth/home"' in public_page.text
    assert 'href="/auth/logout"' in public_page.text
    assert 'href="/admin"' not in public_page.text
    home = client.get("/auth/home", headers=unauthorized, follow_redirects=False)
    assert home.status_code == 303
    assert home.headers["location"] == "/"


def test_navigation_assets_are_responsive_and_touch_friendly(permission_app):
    client, _ = permission_app

    stylesheet = client.get("/static/css/app.css")

    assert stylesheet.status_code == 200
    assert "min-height: 44px" in stylesheet.text
    assert "@media (max-width: 991.98px)" in stylesheet.text
    page = client.get("/admin", headers=_role_header("Volunteer.Admin"))
    assert "navbar-expand-lg" in page.text
    assert "bootstrap.bundle.min.js" in page.text


@pytest.mark.parametrize(
    ("role", "expected_location"),
    [
        ("Volunteer.Admin", "/admin"),
        ("Volunteer.Manager", "/admin"),
        ("Volunteer.CheckIn", "/admin/check-in"),
        ("Volunteer.Police", "/"),
    ],
)
def test_post_login_redirects_to_authorized_landing(
    permission_app, role, expected_location
):
    client, _ = permission_app

    response = client.get(
        "/auth/post-login",
        headers=_role_header(role),
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"] == expected_location


def test_manager_can_edit_mail_templates(permission_app):
    client, Session = permission_app
    headers = _role_header("Volunteer.Manager")
    path = "/admin/einstellungen/mail-templates"
    assert f'href="{path}"' in client.get("/admin", headers=headers).text
    page = client.get(path, headers=headers)
    assert page.status_code == 200
    assert f'action="{path}/email_verification"' in page.text
    update = {
        "subject_template": "Anmeldung für {event_name}",
        "body_template": "Hallo {first_name}, bitte bestätige: {verification_url}",
        "delivery_mode": "manual",
    }
    saved = client.post(
        f"{path}/email_verification",
        headers=headers,
        data=update,
        follow_redirects=False,
    )
    assert saved.status_code == 303
    assert saved.headers["location"] == path
    with Session() as db:
        template = db.scalars(
            select(MailTemplate).where(MailTemplate.key == "email_verification")
        ).one()
        assert {field: getattr(template, field) for field in update} == update


def test_manager_can_send_an_individual_outbox_message(
    permission_app,
    monkeypatch,
):
    client, Session = permission_app
    headers = {**_role_header("Volunteer.Manager"), "Sec-Fetch-Site": "same-origin"}
    monkeypatch.setattr("smtplib.SMTP", FakeSMTP)
    monkeypatch.setattr(FakeSMTP, "sent_messages", [])
    with Session() as db:
        db.add(
            SMTPConfiguration(
                enabled=True, host="smtp.example.org", from_email="sender@example.org"
            )
        )
        message_id = add_message(db).id
    page = client.get("/admin/outbox", headers=headers)
    assert page.status_code == 200
    assert 'action="/admin/outbox/versandweg"' not in page.text
    assert 'href="/admin/einstellungen/mail-templates"' in page.text
    for path in (
        "/admin/mail",
        "/admin/einstellungen/smtp",
    ):
        assert f'href="{path}"' not in page.text
    send_path = f"/admin/outbox/{message_id}/senden"
    assert f'action="{send_path}"' in page.text
    assert not FakeSMTP.sent_messages
    assert (
        client.post(
            send_path,
            headers=headers,
            data={"transport": "smtp"},
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert (
        client.post(send_path, headers=headers, data={"transport": "smtp"}).status_code
        == 422
    )
    assert len(FakeSMTP.sent_messages) == 1
    with Session() as db:
        assert db.get(OutboxMessage, message_id).sent_at
    for path in (
        "/admin/mail/test",
        "/admin/einstellungen/smtp",
    ):
        assert (
            client.post(
                path, headers=headers, data={"recipient": "fixture@example.org"}
            ).status_code
            == 403
        )
    for path, data in [
        ("versandweg", {"transport": "smtp"}),
        ("automatik", {"transport": "smtp", "message_ids": [1]}),
    ]:
        assert (
            client.post(f"/admin/outbox/{path}", headers=headers, data=data).status_code
            == 403
        )


def test_debug_mail_requires_administration_even_in_debug_mode(
    permission_app, monkeypatch
):
    client, _ = permission_app
    monkeypatch.setenv("DEBUG", "true")
    get_settings.cache_clear()
    assert client.get("/debug/mail").status_code == 401
    assert (
        client.get("/debug/mail", headers=_role_header("Volunteer.Manager")).status_code
        == 403
    )
    assert (
        client.get("/debug/mail", headers=_role_header("Volunteer.Admin")).status_code
        == 200
    )


def test_native_outbox_form_supplies_its_origin(permission_app, tmp_path):
    browser = os.environ.get("FORM_TEST_BROWSER")
    if not browser:
        pytest.skip("Set FORM_TEST_BROWSER to a Chrome executable for the browser test")

    client, _ = permission_app
    page = client.get("/admin/outbox", headers=_role_header("Volunteer.Admin"))
    assert page.status_code == 200
    submit_path = "/admin/outbox/versandweg"
    assert f'action="{submit_path}"' in page.text
    # Serve the rendered form over loopback. The receiving endpoint only records
    # the browser's headers; it has no connection to a database or mail provider.
    html = page.text.replace(
        "</body>",
        f"""<script>document.querySelector('form[action="{submit_path}"]').requestSubmit()</script></body>""",
    ).encode()
    page_requested = Event()
    submitted = Event()
    observed = {}

    class FormServer(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path != "/admin/outbox":
                self.send_error(404)
                return
            page_requested.set()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Referrer-Policy", page.headers["referrer-policy"])
            self.end_headers()
            self.wfile.write(html)

        def do_POST(self):
            if self.path != submit_path:
                self.send_error(404)
                return
            observed.update({k: self.headers.get(k) for k in ("Origin", "Referer")})
            self.send_response(204)
            self.end_headers()
            submitted.set()

    with ThreadingHTTPServer(("127.0.0.1", 0), FormServer) as server:
        origin = f"http://127.0.0.1:{server.server_port}"
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            with subprocess.Popen(
                [
                    browser,
                    "--headless",
                    "--no-sandbox",
                    "--disable-background-networking",
                    "--no-first-run",
                    "--no-default-browser-check",
                    f"--user-data-dir={tmp_path / 'browser'}",
                    f"{origin}/admin/outbox",
                ]
            ) as process:
                try:
                    # A cold browser on a busy runner may need longer to start
                    # than the form submission itself. Check each phase separately.
                    assert page_requested.wait(90), "Browser did not reach loopback"
                    assert submitted.wait(20), "Browser did not submit the form"
                    assert observed == {
                        "Origin": origin,
                        "Referer": f"{origin}/admin/outbox",
                    }
                finally:
                    process.terminate()
        finally:
            server.shutdown()
            thread.join()


class _MailDomainOptions(HTMLParser):
    def __init__(self, page):
        super().__init__()
        self.values = {}
        self.in_select = False
        self.feed(page)

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "select":
            self.in_select = attributes.get("id") == "mail-origin"
        elif tag == "option" and self.in_select:
            self.values[attributes["value"]] = "selected" in attributes

    def handle_endtag(self, tag):
        if tag == "select":
            self.in_select = False


def test_only_admin_selects_an_approved_mail_domain(permission_app, monkeypatch):
    client, session_factory = permission_app
    monkeypatch.setenv(
        "MAIL_LINK_ALLOWED_HOSTS", "Join.example.org, events.example.org"
    )
    monkeypatch.setenv("APP_BASE_URL", "https://app.example.org/")
    get_settings.cache_clear()
    admin = _role_header("Volunteer.Admin")
    manager = _role_header("Volunteer.Manager")
    path = "/admin/outbox/mail-domain"
    alias = "https://join.example.org"
    assert path not in client.get("/admin/outbox", headers=manager).text
    page = client.get("/admin/outbox", headers=admin)
    assert _MailDomainOptions(page.text).values == {
        "default": True,
        alias: False,
        "https://events.example.org": False,
    }
    for headers, origin, status in (
        (manager, alias, 403),
        (admin, "https://unlisted.example.org", 422),
        (admin, alias, 303),
    ):
        response = client.post(
            path, headers=headers, data={"origin": origin}, follow_redirects=False
        )
        assert response.status_code == status
    response = client.post(
        "/admin/outbox/versandweg",
        headers=admin,
        data={"transport": "smtp"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    page = client.get("/admin/outbox", headers=admin)
    assert _MailDomainOptions(page.text).values == {
        "default": False,
        alias: True,
        "https://events.example.org": False,
    }
    with session_factory() as db:
        assert mail_link_base_url(db) == alias
        assert (
            list(db.scalars(select(AuditLog.action))).count(
                "outbox.mail_origin_changed"
            )
            == 1
        )
    monkeypatch.setenv("MAIL_LINK_ALLOWED_HOSTS", "join.example.org,invalid")
    get_settings.cache_clear()
    assert client.get("/healthz").status_code == 200
    assert client.post(path, headers=admin, data={"origin": alias}).status_code == 422
    with session_factory() as db:
        assert mail_link_base_url(db) == "https://app.example.org"
    page = client.get("/admin/outbox", headers=admin)
    assert _MailDomainOptions(page.text).values == {"default": True}


@pytest.mark.parametrize(
    "host",
    [
        "*.example.org",
        "https://join.example.org",
        "join.example.org/path",
        "join.example.org:443",
        "127.0.0.1",
        "localhost",
    ],
)
def test_invalid_mail_domain_disables_entire_list(host, monkeypatch, caplog):
    monkeypatch.setenv("MAIL_LINK_ALLOWED_HOSTS", f"join.example.org,{host}")
    assert Settings().mail_link_allowed_hosts == []
    assert "alternate mail domains disabled" in caplog.text
    assert host not in caplog.text


def test_manager_previews_unsaved_template_without_writing(permission_app):
    client, sessions = permission_app
    url = "/admin/einstellungen/mail-templates/vorschau/entwurf"
    draft = {
        "subject_template": "{event_name}",
        "body_template": "Hallo {first_name} <b>Muster</b>\n[[logo]]\n"
        "[[button|Bestätigen|{verification_url}]]",
    }
    preview = client.post(url, headers=_role_header("Volunteer.Manager"), data=draft)
    assert preview.status_code == 200
    assert "Beispielfest" in preview.text
    assert "Hallo Alex &lt;b&gt;Muster&lt;/b&gt;" in preview.text
    assert "/branding/logo" in preview.text
    assert 'href="https://beispiel.invalid/verification_url"' in preview.text
    assert (
        client.post(
            url, headers=_role_header("Volunteer.Checkin"), data=draft
        ).status_code
        == 403
    )
    with sessions() as db:
        assert db.query(OutboxMessage).count() == 0
        assert (
            db.query(MailTemplate)
            .filter(MailTemplate.subject_template == "{event_name}")
            .count()
            == 0
        )


def test_manager_can_remove_one_outbox_message_after_preview(permission_app):
    from app.services.retention import deletion_scope

    client, sessions = permission_app
    headers = _role_header("Volunteer.Manager")
    with sessions() as session:
        ident = add_message(session).id
    url = f"/admin/datenschutz/vorschau/message/{ident}"
    assert client.get(url, headers=_role_header("Volunteer.CheckIn")).status_code == 403
    assert client.get(url, headers=headers).status_code == 200
    with sessions() as session:
        scope = deletion_scope(session, "message", str(ident))
        assert scope.counts
    data = {"kind": "message", "target": str(ident), "digest": scope.digest}
    assert (
        client.post(
            "/admin/datenschutz/bestaetigen", headers=headers, data=data
        ).status_code
        == 422
    )
    data["confirmed"] = "true"
    assert (
        client.post(
            "/admin/datenschutz/bestaetigen", headers=headers, data=data
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/admin/datenschutz/bestaetigen", headers=headers, data=data
        ).status_code
        == 409
    )
    assert (
        client.post(
            "/admin/datenschutz/regeln/outbox",
            headers=headers,
            data={"mode": "off", "days": 7},
        ).status_code
        == 403
    )
