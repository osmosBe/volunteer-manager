"""Store the guardian's consent document with its event registration."""

import sqlalchemy as sa
from alembic import op

revision = "20261202_0022"
down_revision = "20261202_0021"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("volunteers", sa.Column("guardian_info", sa.String(500)))
    op.add_column("volunteers", sa.Column("guardian_document", sa.LargeBinary()))
    op.add_column("volunteers", sa.Column("guardian_document_digest", sa.String(64)))
    op.add_column(
        "volunteers", sa.Column("guardian_approved_at", sa.DateTime(timezone=True))
    )


def downgrade() -> None:
    for name in (
        "guardian_approved_at",
        "guardian_document_digest",
        "guardian_document",
        "guardian_info",
    ):
        op.drop_column("volunteers", name)
