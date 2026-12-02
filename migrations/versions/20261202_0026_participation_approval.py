"""Record explicit participation decisions independently of reserved shift places."""

import sqlalchemy as sa
from alembic import op

revision = "20261202_0026"
down_revision = "20261202_0025"
branch_labels = None
depends_on = None

COPY_UPDATES = (
    (
        "email_changed_verification",
        "Hallo {first_name},\n\nbitte bestätige deine neue E-Mail-Adresse für "
        "{event_name}:\n{verification_url}\n\n",
        "Dein bestätigter Anmelde- und Schichtstatus bleibt unverändert.",
        "Die Änderung deiner Adresse hat keinen Einfluss auf deine Teilnahme "
        "oder deine Schichtzuteilungen.",
    ),
    (
        "waitlist_promoted",
        "Hallo {first_name},\n\n",
        "du bist für die Schicht „{shift_title}“ bei {event_name} von der "
        "Warteliste nachgerückt und nun bestätigt.",
        "für die Schicht „{shift_title}“ bei {event_name} ist ein Platz für "
        "dich frei geworden. Deine Schichtzuteilung wurde aktualisiert.",
    ),
)


def upgrade():
    op.add_column("volunteers", sa.Column("participation_source", sa.String(12)))
    op.add_column(
        "volunteers",
        sa.Column("participation_requested_at", sa.DateTime(timezone=True)),
    )
    op.add_column(
        "volunteers",
        sa.Column("participation_confirmed_at", sa.DateTime(timezone=True)),
    )
    # Update stock wording without overwriting operator-edited bodies or queued mail.
    templates = sa.table("mail_templates", sa.column("key"), sa.column("body_template"))
    for key, prefix, old, new in COPY_UPDATES:
        suffix = "\n\nDein Veranstaltungsteam"
        op.execute(
            templates.update()
            .where(
                templates.c.key == key,
                templates.c.body_template == prefix + old + suffix,
            )
            .values(body_template=prefix + new + suffix)
        )


def downgrade():
    for name in (
        "participation_confirmed_at",
        "participation_requested_at",
        "participation_source",
    ):
        op.drop_column("volunteers", name)
