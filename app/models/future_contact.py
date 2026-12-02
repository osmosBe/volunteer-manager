"""Opt-in address book and per-installation outreach controls."""

from datetime import datetime
from secrets import token_hex

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base
from app.models.core import utcnow


class FutureContact(Base):
    __tablename__ = "future_contacts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    email: Mapped[str] = mapped_column(String(255), unique=True)
    pronouns: Mapped[str | None] = mapped_column(String(100))
    consented_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    consent_text: Mapped[str] = mapped_column(Text)
    renewed: Mapped[bool] = mapped_column(Boolean, default=False)
    source_volunteer_id: Mapped[int | None] = mapped_column(
        ForeignKey("volunteers.id", ondelete="CASCADE"), index=True
    )
    reminded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Internal, per-contact signing key for purpose-bound public links.
    link_key: Mapped[str] = mapped_column(String(64), default=lambda: token_hex(32))


class ContactPolicy(Base):
    __tablename__ = "contact_policy"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    mode: Mapped[str] = mapped_column(String(16), default="disabled")
    duration_days: Mapped[int | None] = mapped_column(Integer)
    reminder_days: Mapped[int | None] = mapped_column(Integer)
    approval_email: Mapped[str | None] = mapped_column(String(255))
    approval_scope: Mapped[str | None] = mapped_column(String(64))
    rate_count: Mapped[int | None] = mapped_column(Integer)
    rate_minutes: Mapped[int | None] = mapped_column(Integer)


class ContactSubmission(Base):
    """Reservations for the organization-wide rolling window, without addresses."""

    __tablename__ = "contact_submissions"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    reserved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class ContactDispatch(Base):
    """Consume one confirmation per preview, including concurrent submissions."""

    __tablename__ = "contact_dispatches"
    nonce: Mapped[str] = mapped_column(String(64), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )
