"""Administrative notifications always lead to an authenticated, read-only preview."""

from app.models import OutboxMessage
from app.services.email_addresses import validate_email_address
from app.services.mail_links import mail_link_base_url


def queue_approval(db, recipient: str, preview_path: str) -> OutboxMessage:
    if not preview_path.startswith("/admin/datenschutz/") or any(
        c in preview_path for c in ("?", "#", "\\", "\n", "\r", "..")
    ):
        raise ValueError("Ungültiges Ziel für die Löschvorschau.")
    url = mail_link_base_url(db).rstrip("/") + preview_path
    message = OutboxMessage(
        kind="privacy_approval",
        subject="Fällige Löschung zur Prüfung",
        body=f"Bitte den aktuellen Löschumfang im Datenschutzdashboard prüfen: {url}",
        recipient_email=validate_email_address(recipient),
        delivery_mode="automatic",
    )
    db.add(message)
    db.flush()
    return message
