"""Store the explicitly selected outbox transport; preserve legacy SMTP delivery."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261130_0018"
down_revision: str | None = "20261130_0017"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    settings = op.create_table(
        "outbox_settings",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("transport", sa.String(20), nullable=False),
        sa.CheckConstraint("id = 1", name="ck_outbox_settings_singleton"),
        sa.CheckConstraint(
            "transport IN ('smtp', 'graph')", name="ck_outbox_transport"
        ),
    )
    op.bulk_insert(settings, [{"id": 1, "transport": "smtp"}])


def downgrade() -> None:
    op.drop_table("outbox_settings")
