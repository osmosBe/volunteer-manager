import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app.auth.models import AuthenticatedUser
from app.database.base import Base
from app.database.session import create_database_engine, get_db
from app.main import app
from app.models import AgeGroup, Event, EventStatus, OutboxMessage, Volunteer
from app.services.invitation_import import MAX_UPLOAD
from app.services.volunteers import deterministic_email_hash
from tests.test_invitation_import import book


@pytest.fixture
def import_admin(tmp_path, monkeypatch):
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
        return permission == "manager"

    monkeypatch.setattr("app.auth.permissions.has_permission", has_permission)
    try:
        yield TestClient(
            app, headers={"Sec-Fetch-Site": "same-origin"}
        ), base, session_factory
    finally:
        app.dependency_overrides.pop(get_db, None)
        engine.dispose()


def test_event_manager_can_preview_without_writing(import_admin):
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
    for status in ("existing", "valid", "duplicate", "invalid"):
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
