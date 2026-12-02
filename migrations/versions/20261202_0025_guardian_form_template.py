"""Add optional blank consent PDFs to templates and newly queued requests."""

import sqlalchemy as sa
from alembic import op

revision = "20261202_0025"
down_revision = "20261202_0024"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table in ("mail_templates", "outbox_messages"):
        op.add_column(table, sa.Column("blank_guardian_form", sa.LargeBinary()))


def downgrade() -> None:
    for table in ("outbox_messages", "mail_templates"):
        op.drop_column(table, "blank_guardian_form")
