"""Prepare an optional approved link origin without changing queued messages."""

import sqlalchemy as sa
from alembic import op

revision = "20261201_0019"
down_revision = "20261130_0018"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "outbox_settings", sa.Column("mail_link_origin", sa.String(255), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("outbox_settings", "mail_link_origin")
