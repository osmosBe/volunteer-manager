"""Event-only invitation recipients; never volunteer registrations."""

from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base
from app.models.core import utcnow


class EventInvitation(Base):
    __tablename__ = "event_invitation_recipients"
    __table_args__ = (
        UniqueConstraint("event_id", "email_hash", name="uq_event_invitation_address"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id", ondelete="CASCADE"))
    email_hash: Mapped[str] = mapped_column(String(64))
    email: Mapped[str | None] = mapped_column(String(255))
    first_name: Mapped[str | None] = mapped_column(String(100))
    last_name: Mapped[str | None] = mapped_column(String(100))
    source: Mapped[str | None] = mapped_column(String(160))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    opted_out_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class EventInvitationManager(Base):
    __tablename__ = "event_invitation_managers"
    __table_args__ = (
        UniqueConstraint("event_id", "subject", name="uq_event_invitation_manager"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id", ondelete="CASCADE"))
    subject: Mapped[str] = mapped_column(String(255))
