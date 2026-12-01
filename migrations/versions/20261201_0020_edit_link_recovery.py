"""Prepare nullable recovery fields before deploying the public link request."""

import sqlalchemy as sa
from alembic import op

revision = "20261201_0020"
down_revision = "20261201_0019"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("volunteers", sa.Column("edit_recovery_hash", sa.String(64)))
    op.add_column(
        "volunteers",
        sa.Column("edit_recovery_requested_at", sa.DateTime(timezone=True)),
    )
    op.create_index(
        "ix_volunteers_edit_recovery_hash",
        "volunteers",
        ["edit_recovery_hash"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index("ix_volunteers_edit_recovery_hash", table_name="volunteers")
    op.drop_column("volunteers", "edit_recovery_requested_at")
    op.drop_column("volunteers", "edit_recovery_hash")
