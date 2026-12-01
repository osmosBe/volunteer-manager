"""Use the operator's approved HTTPS origins only for newly rendered mail links."""

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config.settings import get_settings
from app.models.core import OutboxSettings


def approved_mail_origins() -> list[str]:
    return [f"https://{host}" for host in get_settings().mail_link_allowed_hosts]


def selected_mail_origin(db: Session) -> str | None:
    origin = db.scalar(
        select(OutboxSettings.mail_link_origin).where(OutboxSettings.id == 1)
    )
    return origin if origin in approved_mail_origins() else None


def mail_link_base_url(db: Session) -> str:
    return selected_mail_origin(db) or get_settings().app_base_url.rstrip("/")


def set_mail_origin(db: Session, origin: str | None) -> None:
    if origin is not None and origin not in approved_mail_origins():
        raise ValueError("Diese Mail-Domain ist nicht freigegeben.")
    row = db.get(OutboxSettings, 1)
    if row is None:
        row = OutboxSettings(id=1, transport="smtp")
        db.add(row)
    row.mail_link_origin = origin
