"""Store the optional rendered HTML alongside the text mail snapshot."""

import sqlalchemy as sa
from alembic import op

revision = "20261202_0021"
down_revision = "20261201_0020"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("outbox_messages", sa.Column("html_body", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("outbox_messages", "html_body")
