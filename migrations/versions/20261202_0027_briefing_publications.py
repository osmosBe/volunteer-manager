"""Track explicit briefing publications without processing existing drafts."""

import sqlalchemy as sa
from alembic import op

revision = "20261202_0027"
down_revision = "20261202_0026"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "briefing_publications",
        sa.Column("key", sa.String(32), primary_key=True),
        sa.Column(
            "briefing_id",
            sa.Integer(),
            sa.ForeignKey("briefings.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        ),
        sa.Column("version", sa.String(40), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("delivery_mode", sa.String(20), nullable=False),
        sa.Column("queued_count", sa.Integer(), nullable=False),
        sa.UniqueConstraint(
            "briefing_id", "version", name="uq_briefing_publication_version"
        ),
    )
    op.add_column(
        "outbox_messages", sa.Column("briefing_publication_key", sa.String(32))
    )
    op.create_index(
        "ix_outbox_messages_briefing_publication_key",
        "outbox_messages",
        ["briefing_publication_key"],
    )


def downgrade():
    op.drop_index(
        "ix_outbox_messages_briefing_publication_key", table_name="outbox_messages"
    )
    op.drop_column("outbox_messages", "briefing_publication_key")
    op.drop_table("briefing_publications")
