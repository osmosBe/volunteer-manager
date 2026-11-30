"""SMTP delivery adapter. Passwords remain environment-managed secrets."""

import smtplib
from email.message import EmailMessage

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.config.settings import get_settings
from app.models import OutboxMessage, SMTPConfiguration, Volunteer
from app.models.core import utcnow
from app.services.mail_templates import AUTOMATIC, MANUAL


class MailDeliveryError(RuntimeError):
    pass


def get_smtp_configuration(db: Session) -> SMTPConfiguration | None:
    return db.scalar(select(SMTPConfiguration).order_by(SMTPConfiguration.id).limit(1))


def smtp_password_configured() -> bool:
    secret = get_settings().smtp_password
    return bool(secret and secret.get_secret_value())


def _reserve_delivery(db: Session, message_id: int, transport: str) -> None:
    # A committed reservation survives a process exit after provider acceptance.
    # Row counts from the conditional write work on both SQLite and PostgreSQL.
    reservation = db.execute(
        update(OutboxMessage)
        .where(
            OutboxMessage.id == message_id,
            OutboxMessage.sent_at.is_(None),
            OutboxMessage.attempted_at.is_(None),
            OutboxMessage.delivery_mode.in_([AUTOMATIC, MANUAL]),
            OutboxMessage.volunteer_id.in_(
                select(Volunteer.id).where(Volunteer.anonymized_at.is_(None))
            ),
        )
        .values(attempted_at=utcnow(), attempted_via=transport, last_error=None)
    )
    if reservation.rowcount != 1:
        db.rollback()
        raise MailDeliveryError("Die Nachricht ist nicht zum Versand verfügbar.")
    db.commit()


def send_outbox_message(db: Session, message: OutboxMessage) -> None:
    configuration = get_smtp_configuration(db)
    if configuration is None or not configuration.enabled:
        raise MailDeliveryError("SMTP ist nicht aktiviert.")
    if configuration.use_ssl and configuration.use_starttls:
        raise MailDeliveryError(
            "SSL und STARTTLS dürfen nicht gleichzeitig aktiv sein."
        )
    recipient = message.recipient_email
    if not recipient:
        volunteer = db.get(Volunteer, message.volunteer_id)
        recipient = volunteer.email if volunteer else None
    if not recipient:
        raise MailDeliveryError("Für diese Nachricht fehlt eine Empfängeradresse.")
    password_secret = get_settings().smtp_password
    password = password_secret.get_secret_value() if password_secret else None
    if configuration.username and not password:
        raise MailDeliveryError(
            "SMTP_PASSWORD ist nicht als Environment-Secret gesetzt."
        )

    email = EmailMessage()
    email["From"] = f"{configuration.from_name} <{configuration.from_email}>"
    email["To"] = recipient
    email["Subject"] = message.subject
    email.set_content(message.body)

    smtp_class = smtplib.SMTP_SSL if configuration.use_ssl else smtplib.SMTP
    _reserve_delivery(db, message.id, "smtp")
    submitting = False
    rejected = False
    submission_error = None
    accepted = False
    try:
        with smtp_class(configuration.host, configuration.port, timeout=15) as server:
            if configuration.use_starttls:
                server.starttls()
            if configuration.username:
                server.login(configuration.username, password or "")
            submitting = True
            try:
                server.send_message(email)
            except (OSError, smtplib.SMTPException) as exc:
                # QUIT can mask this exception. Classify the submission itself.
                submission_error = type(exc).__name__
                rejected = isinstance(exc, smtplib.SMTPRecipientsRefused) or (
                    isinstance(exc, smtplib.SMTPResponseException)
                    and 400 <= exc.smtp_code < 600
                )
                raise
            accepted = True
    except (OSError, smtplib.SMTPException) as exc:
        # QUIT can fail after DATA was already acknowledged. Only an explicit
        # rejection or an error before submission is safe to retry.
        if not accepted:
            if not submitting or rejected:
                message.attempted_at = None
                message.attempted_via = None
            message.last_error = submission_error or type(exc).__name__
            db.commit()
            raise MailDeliveryError("SMTP-Versand fehlgeschlagen.") from exc

    message.sent_at = utcnow()
    message.last_error = None
    db.commit()


def send_pending_automatic_messages(db: Session, volunteer_id: int) -> None:
    """Best-effort delivery for messages configured as automatic."""
    configuration = get_smtp_configuration(db)
    if configuration is None or not configuration.enabled:
        return
    messages = list(
        db.scalars(
            select(OutboxMessage)
            .where(
                OutboxMessage.volunteer_id == volunteer_id,
                OutboxMessage.delivery_mode == AUTOMATIC,
                OutboxMessage.sent_at.is_(None),
                OutboxMessage.attempted_at.is_(None),
                OutboxMessage.last_error.is_(None),
            )
            .order_by(OutboxMessage.id)
        )
    )
    for message in messages:
        try:
            send_outbox_message(db, message)
        except MailDeliveryError:
            # Registration/admin state remains committed; admins can retry.
            continue
