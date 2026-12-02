"""Persistent outbox delivery over the explicitly configured transport."""

import smtplib
import ssl
from email.message import EmailMessage

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.config.settings import get_settings
from app.mail.models import MailMessage, MailRecipient
from app.mail.service import (
    MailConfigurationError,
    get_outbox_graph_service,
    mail_diagnostics,
)
from app.models import OutboxMessage, SMTPConfiguration, Volunteer
from app.models.core import OutboxSettings, utcnow
from app.services.email_addresses import EmailAddressError, validate_email_address
from app.services.mail_templates import AUTOMATIC, MANUAL

BATCH_LIMIT = 25


class MailDeliveryError(RuntimeError):
    pass


def get_smtp_configuration(db: Session) -> SMTPConfiguration | None:
    return db.scalar(select(SMTPConfiguration).order_by(SMTPConfiguration.id).limit(1))


def smtp_password_configured() -> bool:
    secret = get_settings().smtp_password
    return bool(secret and secret.get_secret_value())


def _transport_query():
    # Test databases created via create_all and pre-existing SMTP installations
    # without an explicit selection use the same compatible default.
    selection = select(OutboxSettings.transport).where(OutboxSettings.id == 1)
    return func.coalesce(selection.scalar_subquery(), "smtp")


def outbox_transport(db: Session) -> str:
    return db.scalar(select(_transport_query()))


def transport_available(db: Session, transport: str) -> bool:
    if transport == "graph":
        status = mail_diagnostics()
        return (
            status["provider"] == "graph"
            and status["auth_mode"] == "client_secret"
            and bool(status["configured"])
        )
    smtp = get_smtp_configuration(db)
    return bool(
        transport == "smtp"
        and smtp
        and smtp.enabled
        and not (smtp.use_ssl and smtp.use_starttls)
        and (not smtp.username or smtp_password_configured())
    )


def set_outbox_transport(db: Session, transport: str) -> None:
    if transport not in {"smtp", "graph"}:
        raise MailDeliveryError("Ungültiger Versandweg.")
    if transport == "graph" and not transport_available(db, transport):
        raise MailDeliveryError("Microsoft Graph ist nicht vollständig konfiguriert.")
    db.merge(OutboxSettings(id=1, transport=transport))
    db.flush()


def _deliverable_recipient():
    return OutboxMessage.volunteer_id.in_(
        select(Volunteer.id).where(Volunteer.anonymized_at.is_(None))
    ) | (
        OutboxMessage.volunteer_id.is_(None)
        & (OutboxMessage.kind == "privacy_approval")
        & OutboxMessage.recipient_email.is_not(None)
    )


def _reserve_delivery(
    db: Session, message_id: int, transport: str, *, automatic_only: bool
) -> None:
    # A committed reservation survives a process exit after provider acceptance.
    # Row counts from the conditional write work on both SQLite and PostgreSQL.
    statement = (
        update(OutboxMessage)
        .where(
            OutboxMessage.id == message_id,
            _transport_query() == transport,
            OutboxMessage.sent_at.is_(None),
            OutboxMessage.attempted_at.is_(None),
            OutboxMessage.delivery_mode.in_([AUTOMATIC, MANUAL]),
            _deliverable_recipient(),
        )
        .values(attempted_at=utcnow(), attempted_via=transport, last_error=None)
    )
    if automatic_only:
        statement = statement.where(
            OutboxMessage.delivery_mode == AUTOMATIC, OutboxMessage.last_error.is_(None)
        )
    reservation = db.execute(statement)
    if reservation.rowcount != 1:
        db.rollback()
        raise MailDeliveryError("Die Nachricht ist nicht zum Versand verfügbar.")
    db.commit()


def _record_invalid_message(
    db: Session, message_id: int, transport: str, code: str
) -> None:
    db.execute(
        update(OutboxMessage)
        .where(
            OutboxMessage.id == message_id,
            _transport_query() == transport,
            OutboxMessage.sent_at.is_(None),
            OutboxMessage.attempted_at.is_(None),
            OutboxMessage.delivery_mode.in_([MANUAL, AUTOMATIC]),
        )
        .values(last_error=code)
    )
    db.commit()


def _send_smtp(
    db: Session, message: OutboxMessage, recipient: str, *, automatic_only: bool
) -> None:
    configuration = get_smtp_configuration(db)
    if configuration is None or not configuration.enabled:
        raise MailDeliveryError("SMTP ist nicht aktiviert.")
    if configuration.use_ssl and configuration.use_starttls:
        raise MailDeliveryError(
            "SSL und STARTTLS dürfen nicht gleichzeitig aktiv sein."
        )
    password_secret = get_settings().smtp_password
    password = password_secret.get_secret_value() if password_secret else None
    if configuration.username and not password:
        raise MailDeliveryError(
            "SMTP_PASSWORD ist nicht als Environment-Secret gesetzt."
        )

    try:
        email = EmailMessage()
        email["From"] = f"{configuration.from_name} <{configuration.from_email}>"
        email["To"] = recipient
        email["Subject"] = message.subject
        email.set_content(message.body)
        if message.html_body is not None:
            email.add_alternative(message.html_body, subtype="html")
    except ValueError as exc:
        _record_invalid_message(db, message.id, "smtp", "invalid_message")
        raise MailDeliveryError("Ungültige E-Mail-Daten.") from exc

    _reserve_delivery(db, message.id, "smtp", automatic_only=automatic_only)
    submitting = False
    rejected = False
    submission_error = None
    accepted = False
    try:
        if configuration.use_ssl:
            connection = smtplib.SMTP_SSL(
                configuration.host,
                configuration.port,
                timeout=15,
                context=ssl.create_default_context(),
            )
        else:
            connection = smtplib.SMTP(
                configuration.host, configuration.port, timeout=15
            )
        with connection as server:
            if configuration.use_starttls:
                server.starttls(context=ssl.create_default_context())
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


def _send_graph(
    db: Session, message: OutboxMessage, recipient: str, *, automatic_only: bool
) -> None:
    try:
        service = get_outbox_graph_service()
        mail = MailMessage(
            to=[MailRecipient(email=recipient)],
            subject=message.subject,
            text_body=message.body,
            html_body=message.html_body,
        )
    except MailConfigurationError as exc:
        raise MailDeliveryError("Ungültige Graph-Konfiguration.") from exc
    except ValueError as exc:
        _record_invalid_message(db, message.id, "graph", "invalid_message")
        raise MailDeliveryError("Ungültige E-Mail-Daten.") from exc

    _reserve_delivery(db, message.id, "graph", automatic_only=automatic_only)
    try:
        result = service.send(mail)
    except ValueError as exc:
        message.last_error = "submission_unknown"
        db.commit()
        raise MailDeliveryError("E-Mail-Daten ungültig.") from exc
    if not result.success:
        code = result.error_code or "unknown"
        if code in {
            "authentication_failed",
            "authorization_failed",
            "mailbox_not_found",
            "invalid_recipient",
            "throttled",
        }:
            message.attempted_at = None
            message.attempted_via = None
        message.last_error = code
        db.commit()
        raise MailDeliveryError("Übergabe an Microsoft Graph fehlgeschlagen.")


def send_outbox_message(
    db: Session,
    message: OutboxMessage,
    *,
    transport: str | None = None,
    automatic_only: bool = False,
) -> None:
    if transport is None:
        transport = outbox_transport(db)
    recipient = message.recipient_email
    if not recipient:
        volunteer = db.get(Volunteer, message.volunteer_id)
        recipient = volunteer.email if volunteer else None
    try:
        recipient = validate_email_address(recipient or "")
    except EmailAddressError as exc:
        _record_invalid_message(db, message.id, transport, "invalid_recipient")
        raise MailDeliveryError("Ungültige Empfängeradresse.") from exc
    if transport == "graph":
        _send_graph(db, message, recipient, automatic_only=automatic_only)
    elif transport == "smtp":
        _send_smtp(db, message, recipient, automatic_only=automatic_only)
    else:
        raise MailDeliveryError("Ungültiger Versandweg.")
    message.sent_at = utcnow()
    message.last_error = None
    db.commit()


def _pending_automatic_ids():
    return (
        select(OutboxMessage.id)
        .where(
            OutboxMessage.delivery_mode == AUTOMATIC,
            OutboxMessage.sent_at.is_(None),
            OutboxMessage.attempted_at.is_(None),
            OutboxMessage.last_error.is_(None),
            _deliverable_recipient(),
        )
        .order_by(OutboxMessage.id)
    )


def next_outbox_batch(db: Session) -> list[int]:
    return list(db.scalars(_pending_automatic_ids().limit(BATCH_LIMIT)))


def deliver_automatic_ids(db: Session, ids: list[int], transport: str) -> int:
    if not transport_available(db, transport):
        return 0
    sent = 0
    for message_id in ids:
        message = db.get(OutboxMessage, message_id)
        if message is None:
            continue
        try:
            send_outbox_message(db, message, transport=transport, automatic_only=True)
        except MailDeliveryError:
            continue
        sent += 1
    return sent


def send_pending_automatic_messages(db: Session, volunteer_id: int) -> None:
    ids = list(
        db.scalars(
            _pending_automatic_ids().where(OutboxMessage.volunteer_id == volunteer_id)
        )
    )
    if ids:
        deliver_automatic_ids(db, ids, outbox_transport(db))
