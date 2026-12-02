"""Start the archive clock on a known transition; keep all policies opt-in."""

import sqlalchemy as sa
from alembic import op

revision = "20261202_0023"
down_revision = "20261202_0022"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("outbox_messages") as batch:
        batch.alter_column("volunteer_id", existing_type=sa.Integer(), nullable=True)
    op.add_column("events", sa.Column("archived_at", sa.DateTime(timezone=True)))
    op.create_table(
        "retention_policies",
        sa.Column("kind", sa.String(32), primary_key=True),
        sa.Column("days", sa.Integer, nullable=False),
        sa.Column("mode", sa.String(20), nullable=False),
        sa.Column("recipient", sa.String(255)),
        sa.Column("notified_scope", sa.String(64)),
        sa.CheckConstraint("days BETWEEN 1 AND 36500", name="ck_retention_days"),
        sa.CheckConstraint(
            "mode IN ('off', 'confirm', 'automatic')", name="ck_retention_mode"
        ),
        sa.CheckConstraint(
            "mode != 'confirm' OR recipient IS NOT NULL", name="ck_retention_recipient"
        ),
    )


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text("SELECT COUNT(*) FROM outbox_messages WHERE volunteer_id IS NULL")
    ):
        raise RuntimeError(
            "Standalone mail exists. Review the rollback before proceeding."
        )
    with op.batch_alter_table("outbox_messages") as batch:
        batch.alter_column("volunteer_id", existing_type=sa.Integer(), nullable=False)
    op.drop_table("retention_policies")
    op.drop_column("events", "archived_at")
