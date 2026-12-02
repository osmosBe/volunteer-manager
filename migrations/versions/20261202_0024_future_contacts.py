"""Create an empty opt-in address book and leave scheduling disabled."""

import sqlalchemy as sa
from alembic import op

revision = "20261202_0024"
down_revision = "20261202_0023"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "volunteers",
        sa.Column("future_contact_consented_at", sa.DateTime(timezone=True)),
    )
    op.add_column("volunteers", sa.Column("future_contact_text", sa.Text))

    op.create_table(
        "future_contacts",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("email", sa.String(255), unique=True, nullable=False),
        sa.Column("pronouns", sa.String(100)),
        sa.Column("consented_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("consent_text", sa.Text, nullable=False),
        sa.Column("renewed", sa.Boolean, nullable=False),
        sa.Column(
            "source_volunteer_id",
            sa.Integer,
            sa.ForeignKey("volunteers.id", ondelete="CASCADE"),
        ),
        sa.Column("reminded_at", sa.DateTime(timezone=True)),
        sa.Column("link_key", sa.String(64), nullable=False),
    )
    op.create_index(
        "ix_future_contacts_source_volunteer_id",
        "future_contacts",
        ["source_volunteer_id"],
    )
    policy = op.create_table(
        "contact_policy",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("mode", sa.String(16), nullable=False),
        sa.Column("duration_days", sa.Integer),
        sa.Column("reminder_days", sa.Integer),
        sa.Column("approval_email", sa.String(255)),
        sa.Column("approval_scope", sa.String(64)),
        sa.Column("rate_count", sa.Integer),
        sa.Column("rate_minutes", sa.Integer),
    )
    op.bulk_insert(policy, [{"id": 1, "mode": "disabled"}])
    op.create_table(
        "contact_submissions",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("reserved_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_contact_submissions_reserved_at", "contact_submissions", ["reserved_at"]
    )
    op.create_table(
        "contact_dispatches",
        sa.Column("nonce", sa.String(64), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    with op.batch_alter_table("outbox_messages") as batch:
        batch.add_column(sa.Column("contact_mail_key", sa.String(64)))
        batch.add_column(
            sa.Column("contact_reminder_expiry", sa.DateTime(timezone=True))
        )
        batch.add_column(sa.Column("future_contact_id", sa.Integer))
        batch.create_foreign_key(
            "fk_outbox_future_contact",
            "future_contacts",
            ["future_contact_id"],
            ["id"],
            ondelete="CASCADE",
        )
        batch.create_index(
            "ix_outbox_messages_future_contact_id", ["future_contact_id"]
        )


def downgrade():
    db = op.get_bind()
    if db.scalar(sa.text("SELECT COUNT(*) FROM future_contacts")):
        raise RuntimeError(
            "Existing contact consents require an operator-reviewed rollback."
        )
    with op.batch_alter_table("outbox_messages") as batch:
        batch.drop_index("ix_outbox_messages_future_contact_id")
        batch.drop_constraint("fk_outbox_future_contact", type_="foreignkey")
        batch.drop_column("future_contact_id")
        batch.drop_column("contact_mail_key")
        batch.drop_column("contact_reminder_expiry")
    op.drop_table("contact_dispatches")
    op.drop_table("contact_submissions")
    op.drop_table("contact_policy")
    op.drop_table("future_contacts")
    op.drop_column("volunteers", "future_contact_text")
    op.drop_column("volunteers", "future_contact_consented_at")
