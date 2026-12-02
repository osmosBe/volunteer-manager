"""Check that the earliest deployed schema can carry existing data to head."""

import os
import subprocess
import sys

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text


def test_upgrade_preserves_existing_registration(tmp_path):
    url = os.environ.get(
        "MIGRATION_UPGRADE_TEST_URL", f"sqlite:///{tmp_path / 'upgrade.sqlite'}"
    )
    engine = create_engine(url)
    assert not inspect(engine).get_table_names(), "Use a fresh disposable test database"
    env = {**os.environ, "DATABASE_URL": url}

    def upgrade(revision):
        subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", revision], env=env, check=True
        )

    upgrade("20260630_0001")
    with engine.begin() as conn:
        conn.execute(text("""
                INSERT INTO events
                (id, name, slug, status, created_at, updated_at)
                VALUES (11, 'Fixture event', 'fixture-event', 'active',
                        CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                """))
        conn.execute(text("""
                INSERT INTO volunteers
                (id, event_id, first_name, last_name, email, email_normalized,
                 email_hash, age_group, birth_date_verified, status,
                 created_at, updated_at)
                VALUES (22, 11, 'Test', 'Person', 'fixture@example.invalid',
                        'fixture@example.invalid', 'fixture-hash', 'adult',
                        FALSE, 'assigned', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                """))
        conn.execute(text("""
                INSERT INTO shifts
                (id, event_id, title, starts_at, ends_at, needed_count,
                 min_age_group, allows_minors, requires_birth_date,
                 requires_police_export,
                 created_at, updated_at)
                VALUES (33, 11, 'Fixture shift', '2026-07-01 09:00:00',
                        '2026-07-01 10:00:00', 2, 'adult', FALSE, FALSE, FALSE,
                        CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                """))
        conn.execute(text("""
                INSERT INTO shift_assignments
                (id, volunteer_id, shift_id, assignment_status, eligibility_status,
                 created_at, updated_at)
                VALUES (44, 22, 33, 'confirmed', 'eligible',
                        CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                """))

    upgrade("20260816_0016")
    with engine.begin() as conn:
        conn.execute(text("""
                INSERT INTO briefings
                (id, event_id, title, content, created_at, updated_at)
                VALUES (66, 11, 'Historical draft', 'Original briefing',
                        CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                """))
        conn.execute(text("""
                INSERT INTO outbox_messages
                (id, volunteer_id, kind, subject, body,
                 recipient_email, delivery_mode, created_at)
                VALUES (55, 22, 'email_verification', 'Fixture', 'Fixture',
                        'fixture@example.invalid', 'automatic', CURRENT_TIMESTAMP)
                """))

    custom_body = "Eigene Nachricht mit {shift_title} und {event_name}."
    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE mail_templates SET body_template = :body "
                "WHERE key = 'waitlist_promoted'"
            ),
            {"body": custom_body},
        )
        # The second template keeps its original body and a customized delivery mode.
        conn.execute(
            text(
                "UPDATE mail_templates SET delivery_mode = 'manual' "
                "WHERE key = 'email_changed_verification'"
            )
        )

    head = ScriptDirectory.from_config(Config("alembic.ini")).get_current_head()
    for _ in range(2):
        upgrade("head")
        with engine.connect() as conn:
            assert conn.scalar(text("SELECT version_num FROM alembic_version")) == head
            assert (
                conn.scalar(text("SELECT transport FROM outbox_settings WHERE id = 1"))
                == "smtp"
            )
            assert (
                conn.scalar(
                    text("SELECT mail_link_origin FROM outbox_settings WHERE id = 1")
                )
                is None
            )
            waiting = conn.execute(text("""
                    SELECT delivery_mode, attempted_at, attempted_via,
                           sent_at, last_error, briefing_publication_key
                    FROM outbox_messages WHERE id = 55
                    """)).one()
            assert tuple(waiting) == ("automatic", None, None, None, None, None)
            assert conn.scalar(text("SELECT count(*) FROM briefing_publications")) == 0
            assert conn.scalar(text("SELECT content FROM briefings WHERE id = 66")) == (
                "Original briefing"
            )
            assert (
                conn.scalar(
                    text(
                        "SELECT body_template FROM mail_templates "
                        "WHERE key = 'waitlist_promoted'"
                    )
                )
                == custom_body
            )
            body, mode = conn.execute(
                text(
                    "SELECT body_template, delivery_mode FROM mail_templates "
                    "WHERE key = 'email_changed_verification'"
                )
            ).one()
            assert "Die Änderung deiner Adresse hat keinen Einfluss" in body
            assert mode == "manual"
            assert conn.execute(text("""
                    SELECT participation_source, participation_requested_at,
                           participation_confirmed_at
                    FROM volunteers WHERE id = 22
                    """)).one() == (None, None, None)
            assert conn.scalar(text("SELECT count(*) FROM outbox_messages")) == 1
            record = conn.execute(text("""
                    SELECT e.slug, e.status, v.email, v.status, s.title,
                           a.assignment_status, a.eligibility_status, a.source,
                           e.goodiebag_offered, s.goodiebag_override
                    FROM shift_assignments a
                    JOIN shifts s ON s.id = a.shift_id
                    JOIN volunteers v ON v.id = a.volunteer_id
                    JOIN events e ON e.id = s.event_id AND e.id = v.event_id
                    WHERE a.id = 44
                    """)).one()
            assert tuple(record) == (
                "fixture-event",
                "active",
                "fixture@example.invalid",
                "assigned",
                "Fixture shift",
                "confirmed",
                "eligible",
                "public",
                False,
                None,
            )
    engine.dispose()
