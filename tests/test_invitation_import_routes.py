import re

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy.orm import sessionmaker

from app.auth.models import AuthenticatedUser
from app.database.base import Base
from app.database.session import create_database_engine, get_db
from app.main import app
from app.models import (
    AgeGroup,
    Block,
    BlockCategory,
    Event,
    EventInvitation,
    EventStatus,
    OutboxMessage,
    Volunteer,
)
from app.services.invitation_import import MAX_UPLOAD
from app.services.volunteers import deterministic_email_hash
from tests.test_invitation_import import book


@pytest.fixture
def import_admin(tmp_path, monkeypatch):
    from app.config.settings import get_settings

    monkeypatch.setattr(
        get_settings(), "session_secret", SecretStr("test-preview-secret")
    )
    engine = create_database_engine(f"sqlite:///{tmp_path / 'event-import.db'}")
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine)
    with session_factory() as db:
        event = Event(name="Demo eins", slug="demo-eins", status=EventStatus.draft)
        other = Event(name="Demo zwei", slug="demo-zwei", status=EventStatus.draft)
        for model, address in [
            (event, "known@example.invalid"),
            (other, "elsewhere@example.invalid"),
        ]:
            db.add(
                Volunteer(
                    event=model,
                    first_name="Demo",
                    last_name="Person",
                    email=address,
                    email_normalized=address,
                    email_hash=deterministic_email_hash(address),
                    age_group=AgeGroup.adult,
                )
            )
        db.commit()
        base = f"/admin/veranstaltungen/{event.id}"

    def open_db():
        with session_factory() as db:
            yield db

    app.dependency_overrides[get_db] = open_db
    monkeypatch.setattr(
        "app.auth.permissions.get_current_user",
        lambda request: AuthenticatedUser(user_id="demo"),
    )

    def has_permission(user, permission, *, db):
        return permission == "admin"

    monkeypatch.setattr("app.auth.permissions.has_permission", has_permission)
    try:
        yield TestClient(
            app, headers={"Sec-Fetch-Site": "same-origin"}
        ), base, session_factory
    finally:
        app.dependency_overrides.pop(get_db, None)
        engine.dispose()


def test_admin_can_preview_without_writing(import_admin):
    client, base, session_factory = import_admin
    url = f"{base}/einladungen/import"
    assert url in client.get(base).text
    response = client.post(
        url,
        files={
            "file": (
                "demo.xlsx",
                book(
                    ("E-Mail", "Vorname"),
                    ("KNOWN@example.invalid", "Bekannt"),
                    ("elsewhere@example.invalid", "<b>Demo</b>"),
                    ("known@example.invalid", "Duplikat"),
                    ("ungültig", "Nicht anzeigen"),
                ),
            )
        },
    )
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    for status in ("registered", "valid", "duplicate", "invalid"):
        assert response.text.count(f'data-status="{status}"') == 1
    assert "&lt;b&gt;Demo&lt;/b&gt;" in response.text
    assert "Nicht anzeigen" not in response.text
    with session_factory() as db:
        assert db.query(Volunteer).count() == 2
        assert db.query(OutboxMessage).count() == 0


def test_preview_rejects_bad_uploads_and_cross_origin(import_admin):
    client, base, _ = import_admin
    url = f"{base}/einladungen/import"
    for name, payload in [("demo.csv", b"a,b"), ("demo.xlsx", b"x" * (MAX_UPLOAD + 1))]:
        assert client.post(url, files={"file": (name, payload)}).status_code == 422
    assert client.post(url, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403


def test_checkin_role_cannot_use_preview(import_admin, monkeypatch):
    client, base, _ = import_admin
    monkeypatch.setattr(
        "app.auth.permissions.has_permission",
        lambda user, permission, db: permission == "checkin",
    )
    url = f"{base}/einladungen/import"
    assert client.get(url).status_code == 403
    assert client.post(url).status_code == 403


def _preview(client, url, payload):
    preview = client.post(url, files={"file": ("demo.xlsx", payload)})
    assert preview.status_code == 200
    return re.search(r'name="token" value="([^"]+)"', preview.text).group(1)


def _confirm(client, url, payload, token, source="Vereinsliste", authorized="yes"):
    return client.post(
        f"{url}/uebernehmen",
        data={"token": token, "source": source, "authorized": authorized},
        files={"file": ("demo.xlsx", payload)},
    )


def test_confirm_rechecks_optouts_and_blocks_and_has_no_mail(import_admin):
    client, base, session_factory = import_admin
    url = f"{base}/einladungen/import"
    payload = book(
        ("E-Mail", "Vorname"),
        ("declines@example.invalid", "Demo"),
        ("blocked@example.invalid", "Demo"),
        ("new@example.invalid", "Erste Fassung"),
        ("known@example.invalid", "Bereits angemeldet"),
    )
    token = _preview(client, url, payload)
    assert (
        client.post(
            f"{url}/sperren",
            data={"email": "declines@example.invalid"},
            follow_redirects=False,
        ).status_code
        == 303
    )
    with session_factory() as db:
        db.add(
            Block(
                block_category=BlockCategory.other,
                email_hash=deterministic_email_hash("blocked@example.invalid"),
            )
        )
        db.commit()
    assert _confirm(client, url, payload, token, authorized="no").status_code == 422
    changed = book(("E-Mail",), ("changed@example.invalid",))
    assert _confirm(client, url, changed, token).status_code == 422
    assert _confirm(client, url, payload, token).status_code == 200
    replay = _confirm(client, url, payload, token, source="Nicht überschreiben")
    assert "0 Kontakte übernommen" in replay.text
    result = client.get(url)
    assert "new@example.invalid" in result.text
    assert "declines@example.invalid" not in result.text
    with session_factory() as db:
        active = db.query(EventInvitation).filter_by(opted_out_at=None).one()
        assert active.email == "new@example.invalid"
        assert active.first_name == "Erste Fassung"
        assert active.source == "Vereinsliste"
        assert db.query(EventInvitation).count() == 2  # one contact plus opt-out hash
        assert db.query(Volunteer).count() == 2
        assert db.query(OutboxMessage).count() == 0


def test_confirm_binds_preview_to_event_and_rejects_manager(import_admin, monkeypatch):
    client, base, session_factory = import_admin
    url = f"{base}/einladungen/import"
    payload = book(("E-Mail",), ("new@example.invalid",))
    token = _preview(client, url, payload)
    with session_factory() as db:
        other = db.query(Event).filter_by(slug="demo-zwei").one().id
    other_url = f"/admin/veranstaltungen/{other}/einladungen/import"
    assert _confirm(client, other_url, payload, token).status_code == 422
    monkeypatch.setattr(
        "app.auth.permissions.get_current_user",
        lambda request: AuthenticatedUser(user_id="different-admin"),
    )
    assert _confirm(client, url, payload, token).status_code == 422
    monkeypatch.setattr(
        "app.auth.permissions.has_permission",
        lambda user, permission, db: permission == "manager",
    )
    assert client.get(url).status_code == 403
    assert _confirm(client, url, payload, token).status_code == 403
    assert (
        client.post(f"{url}/sperren", data={"email": "new@example.invalid"}).status_code
        == 403
    )


def test_archived_event_retention_cascades_and_counts_recipients(import_admin):
    from app.services.event_invitations import opt_out_invitation
    from app.services.retention import apply_scope, deletion_scope

    _, base, session_factory = import_admin
    event_id = int(base.rsplit("/", 1)[1])
    with session_factory() as db:
        opt_out_invitation(db, event_id, "declines@example.invalid")
        event = db.get(Event, event_id)
        event.status = EventStatus.archived
        db.commit()
        scope = deletion_scope(db, "event", str(event_id), lock=True)
        assert scope.counts["event_invitation_recipients"] == 1
        apply_scope(db, scope, actor="admin")
        db.commit()
        assert db.query(EventInvitation).count() == 0
        assert db.query(Event).count() == 1


def test_person_can_be_found_in_privacy_review_and_erased(import_admin):
    from app.services.event_invitations import opt_out_invitation
    from app.services.privacy_export import find_candidates, render_copy
    from app.services.retention import apply_scope, deletion_scope

    _, base, session_factory = import_admin
    event_id = int(base.rsplit("/", 1)[1])
    address = "declines@example.invalid"
    with session_factory() as db:
        opt_out_invitation(db, event_id, address)
        candidates = find_candidates(db, address)
        report = render_copy(db, candidates, list(candidates))
        assert "Veranstaltungsbezogene Einladungsliste" in report
        assert "Ausschluss-am" in report.replace(" ", "-")
        assert deterministic_email_hash(address) not in report
        scope = deletion_scope(db, "person", address, lock=True)
        assert scope.counts["event_invitation_recipients"] == 1
        apply_scope(db, scope, actor="admin")
        db.commit()
        assert db.query(EventInvitation).count() == 0
        assert db.query(Event).count() == 2


def test_confirm_does_not_add_row_shown_as_blocked_in_preview(import_admin):
    client, base, session_factory = import_admin
    url = f"{base}/einladungen/import"
    payload = book(
        ("E-Mail",),
        ("blocked@example.invalid",),
        ("eligible@example.invalid",),
    )
    with session_factory() as db:
        db.add(
            Block(
                block_category=BlockCategory.other,
                email_hash=deterministic_email_hash("blocked@example.invalid"),
            )
        )
        db.commit()
    token = _preview(client, url, payload)
    with session_factory() as db:
        db.query(Block).delete()
        db.commit()
    assert _confirm(client, url, payload, token).status_code == 200
    with session_factory() as db:
        assert db.query(EventInvitation).one().email == "eligible@example.invalid"


def test_event_manager_grant_does_not_follow_another_event(import_admin, monkeypatch):
    client, base, session_factory = import_admin
    url = f"{base}/einladungen/import"
    with session_factory() as db:
        other = db.query(Event).filter_by(slug="demo-zwei").one().id
    other_url = f"/admin/veranstaltungen/{other}/einladungen/import"
    assert (
        client.post(
            f"{url}/berechtigung",
            data={"subject": "manager-a", "action": "grant"},
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert (
        client.post(
            f"{other_url}/berechtigung",
            data={"subject": "manager-b", "action": "grant"},
            follow_redirects=False,
        ).status_code
        == 303
    )

    user_id = "manager-a"

    def current_user(request):
        return AuthenticatedUser(user_id=user_id)

    monkeypatch.setattr("app.auth.permissions.get_current_user", current_user)
    monkeypatch.setattr(
        "app.auth.permissions.has_permission",
        lambda user, permission, db: permission
        == ("admin" if user.user_id == "demo" else "manager"),
    )
    assert client.get(url).status_code == 200
    assert client.get(other_url).status_code == 403
    assert url in client.get(base).text
    assert (
        client.post(
            f"{url}/berechtigung", data={"subject": "manager-b", "action": "grant"}
        ).status_code
        == 403
    )
    payload = book(("E-Mail",), ("new@example.invalid",))
    token = _preview(client, url, payload)
    user_id = "manager-b"
    assert client.get(url).status_code == 403
    assert client.get(other_url).status_code == 200
    assert _confirm(client, url, payload, token).status_code == 403
    user_id = "demo"
    assert (
        client.post(
            f"{url}/berechtigung",
            data={"subject": "manager-a", "action": "revoke"},
            follow_redirects=False,
        ).status_code
        == 303
    )
    user_id = "manager-a"
    assert _confirm(client, url, payload, token).status_code == 403
    with session_factory() as db:
        assert db.query(EventInvitation).count() == 0


def test_recipients_are_separately_selected_and_rechecked(import_admin):
    client, base, session_factory = import_admin
    url = f"{base}/einladungen/import"
    payload = book(("E-Mail",), ("new@example.invalid",))
    token = _preview(client, url, payload)
    assert _confirm(client, url, payload, token).status_code == 200
    with session_factory() as db:
        row_id = db.query(EventInvitation).one().id
        other = db.query(Event).filter_by(slug="demo-zwei").one().id
    other_url = f"/admin/veranstaltungen/{other}/einladungen/import"
    assert (
        client.post(f"{other_url}/auswahl", data={"recipient_ids": row_id}).status_code
        == 422
    )
    selected = client.post(f"{url}/auswahl", data={"recipient_ids": row_id})
    assert "1 ausgewählt, 0 nicht mehr verfügbar" in selected.text
    assert (
        client.post(
            f"{url}/sperren",
            data={"email": "new@example.invalid"},
            follow_redirects=False,
        ).status_code
        == 303
    )
    selected = client.post(f"{url}/auswahl", data={"recipient_ids": row_id})
    assert "0 ausgewählt, 1 nicht mehr verfügbar" in selected.text
    assert "new@example.invalid" not in selected.text
    with session_factory() as db:
        assert db.query(OutboxMessage).count() == 0
