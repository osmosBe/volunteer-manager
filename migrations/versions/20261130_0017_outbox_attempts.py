"""Record irreversible outbox delivery attempts before contacting a mail provider."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261130_0017"
down_revision: str | None = "20260816_0016"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "outbox_messages",
        sa.Column("attempted_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "outbox_messages", sa.Column("attempted_via", sa.String(20), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("outbox_messages", "attempted_via")
    op.drop_column("outbox_messages", "attempted_at")
