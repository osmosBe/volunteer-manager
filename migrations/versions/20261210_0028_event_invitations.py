"""Add event-bound invitation recipient records.

Revision ID: 20261210_0028
Revises: 20261202_0027
"""

import sqlalchemy as sa
from alembic import op

revision = "20261210_0028"
down_revision = "20261202_0027"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "event_invitation_recipients",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "event_id",
            sa.Integer(),
            sa.ForeignKey("events.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("email_hash", sa.String(64), nullable=False),
        sa.Column("email", sa.String(255), nullable=True),
        sa.Column("first_name", sa.String(100), nullable=True),
        sa.Column("last_name", sa.String(100), nullable=True),
        sa.Column("source", sa.String(160), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("opted_out_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint(
            "event_id", "email_hash", name="uq_event_invitation_address"
        ),
    )

    op.create_table(
        "event_invitation_managers",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "event_id",
            sa.Integer(),
            sa.ForeignKey("events.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("subject", sa.String(255), nullable=False),
        sa.UniqueConstraint("event_id", "subject", name="uq_event_invitation_manager"),
    )


def downgrade() -> None:
    op.drop_table("event_invitation_managers")
    op.drop_table("event_invitation_recipients")
