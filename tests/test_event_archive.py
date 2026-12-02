import os
import re
from datetime import timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app.config.settings import get_settings
from app.database.base import Base
from app.database.session import create_database_engine, get_db
from app.main import app
from app.models import AuditLog, Event, EventStatus
from app.models.core import RetentionPolicy, utcnow
from app.services.admin import record_audit
from app.services.future_contacts import as_utc
from app.services.permissions import bootstrap_permissions
from app.services.retention_schedule import run_rule
from tests.test_permission_routes import _role_header

ARCHIVE = "/admin/datenschutz/archiv"


@pytest.fixture
def case(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTH_MODE", "easyauth")
    get_settings.cache_clear()
    url = os.getenv("POSTGRES_TEST_URL")
    engine = create_database_engine(url or f"sqlite:///{tmp_path/'archive.db'}")
    if not url:
        Base.metadata.create_all(engine)
    with engine.connect() as conn, conn.begin() as outer:
        if not url:
            conn.exec_driver_sql("BEGIN")
        factory = sessionmaker(bind=conn, join_transaction_mode="create_savepoint")
        with factory.begin() as db:
            bootstrap_permissions(db)

        def sessions():
            with factory() as db:
                yield db

        monkeypatch.setitem(app.dependency_overrides, get_db, sessions)
        try:
            yield TestClient(
                app,
                headers={
                    **_role_header("Volunteer.Manager"),
                    "Sec-Fetch-Site": "same-origin",
                },
            ), factory
        finally:
            outer.rollback()
            get_settings.cache_clear()
    engine.dispose()


def test_both_archive_routes_hide_the_event_and_start_only_one_clock(case):
    client, factory = case
    form = {
        "name": "Zeitplan",
        "start_date": "2027-01-15",
        "end_date": "2027-01-16",
        "registration_open_date": "2026-12-01",
        "registration_close_date": "2027-01-14",
        "slug": uuid4().hex,
        "status": "registration_open",
        "is_public": "true",
    }
    result = client.post(
        "/admin/veranstaltungen/neu", data=form, follow_redirects=False
    )
    assert result.status_code == 303
    path = result.headers["location"]
    ident = int(path.rsplit("/", 1)[1])
    assert client.get("/veranstaltungen/" + form["slug"]).status_code == 200
    assert client.post(path + "/archivieren", follow_redirects=False).status_code == 303
    with factory() as db:
        initial = db.get(Event, ident).archived_at
        assert initial is not None
    assert client.get("/veranstaltungen/" + form["slug"]).status_code == 404
    assert client.post(path + "/archivieren", follow_redirects=False).status_code == 303
    form["status"] = "archived"
    assert (
        client.post(path + "/bearbeiten", data=form, follow_redirects=False).status_code
        == 303
    )
    with factory() as db:
        event = db.get(Event, ident)
        assert not event.is_public and event.archived_at == initial
        assert (
            len(
                db.scalars(
                    select(AuditLog).where(
                        AuditLog.entity_type == "event",
                        AuditLog.entity_id == str(ident),
                        AuditLog.action == "event.archived",
                    )
                ).all()
            )
            == 1
        )
    assert f"{ARCHIVE}/{ident}" in client.get(path).text
    form["status"] = "registration_open"
    assert (
        client.post(path + "/bearbeiten", data=form, follow_redirects=False).status_code
        == 303
    )
    with factory() as db:
        assert db.get(Event, ident).archived_at is None
    form["status"] = "archived"
    assert (
        client.post(path + "/bearbeiten", data=form, follow_redirects=False).status_code
        == 303
    )
    with factory() as db:
        event = db.get(Event, ident)
        assert event.archived_at >= initial and not event.is_public


def test_legacy_recovery_is_explicit_and_never_uses_an_old_reopened_state(case):
    client, factory = case
    now = utcnow()
    with factory.begin() as db:
        old = Event(
            name="Belegtes Archiv",
            slug=uuid4().hex,
            status=EventStatus.archived,
            created_at=now - timedelta(days=60),
        )
        unknown = Event(
            name="Archiv nach Wiederöffnung",
            slug=uuid4().hex,
            status=EventStatus.archived,
            created_at=now - timedelta(days=60),
        )
        active = Event(
            name="Laufender Einsatz", slug=uuid4().hex, status=EventStatus.active
        )
        db.add_all([old, unknown, active])
        db.flush()
        for event in (old, unknown):
            entry = record_audit(
                db, action="event.archived", entity_type="event", entity_id=event.id
            )
            entry.created_at = now - timedelta(days=45)
        last = record_audit(
            db,
            action="event.updated",
            entity_type="event",
            entity_id=old.id,
            changes={"status": "archived"},
        )
        last.created_at = now - timedelta(days=35)
        reopened = record_audit(
            db,
            action="event.updated",
            entity_type="event",
            entity_id=unknown.id,
            changes={"status": "registration_open"},
        )
        reopened.created_at = now - timedelta(days=30)
        db.merge(RetentionPolicy(kind="events", days=7, mode="automatic"))
        db.flush()
        oid, uid, aid, evidence = old.id, unknown.id, active.id, last.id
    assert ARCHIVE in client.get("/admin/datenschutz").text
    inventory = client.get(ARCHIVE)
    assert inventory.status_code == 200 and "Fristbeginn fehlt" in inventory.text
    assert (
        "Belegtes Archiv" in inventory.text
        and "Laufender Einsatz" not in inventory.text
    )
    opath, upath = f"{ARCHIVE}/{oid}", f"{ARCHIVE}/{uid}"
    assert "Belegten Zeitpunkt" in client.get(opath).text
    assert "Belegten Zeitpunkt" not in client.get(upath).text

    def version(path):
        return re.search(
            r'name="version" value="([a-f0-9]{64})"', client.get(path).text
        ).group(1)

    old_version, unknown_version = version(opath), version(upath)
    rule = "/admin/datenschutz/regeln/events"
    assert "Belegtes Archiv" not in client.get(rule).text
    assert (
        client.post(
            opath + "/fristbeginn",
            data={"source": "audit", "evidence_id": evidence, "version": old_version},
            headers=_role_header("Volunteer.CheckIn"),
        ).status_code
        == 403
    )
    assert (
        client.post(
            upath + "/fristbeginn",
            data={
                "source": "audit",
                "evidence_id": evidence,
                "version": unknown_version,
            },
        ).status_code
        == 409
    )
    with factory.begin() as db:
        run_rule(db, "events", now)
        assert db.get(Event, oid).archived_at is None
        db.get(RetentionPolicy, "events").days = 8
    assert (
        client.post(
            opath + "/fristbeginn",
            data={"source": "audit", "evidence_id": evidence, "version": old_version},
        ).status_code
        == 409
    )
    old_version, unknown_version = version(opath), version(upath)
    saved = client.post(
        opath + "/fristbeginn",
        data={"source": "audit", "evidence_id": evidence, "version": old_version},
        follow_redirects=False,
    )
    assert saved.status_code == 303
    assert saved.headers["location"] == ARCHIVE
    assert (
        client.post(
            upath + "/fristbeginn",
            data={"source": "now", "version": unknown_version},
            follow_redirects=False,
        ).status_code
        == 303
    )
    with factory() as db:
        assert as_utc(db.get(Event, oid).archived_at) == now - timedelta(days=35)
        new_start = db.get(Event, uid).archived_at
        assert as_utc(new_start) >= now
    assert (
        client.post(
            upath + "/fristbeginn",
            data={"source": "now", "version": unknown_version},
            follow_redirects=False,
        ).status_code
        == 303
    )
    report = client.get(rule)
    assert (
        "Belegtes Archiv" in report.text
        and "Archiv nach Wiederöffnung" not in report.text
    )
    digest = re.search(r'name="digest" value="([a-f0-9]{64})"', report.text).group(1)
    assert (
        client.post(
            "/admin/datenschutz/bestaetigen",
            data={
                "kind": "rule",
                "target": "events",
                "digest": digest,
                "confirmed": "true",
            },
        ).status_code
        == 200
    )
    with factory() as db:
        assert db.get(Event, oid) is None
        assert db.get(Event, uid).archived_at == new_start
        assert db.get(Event, aid) is not None
