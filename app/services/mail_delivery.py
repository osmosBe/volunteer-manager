"""Persistent outbox delivery over the explicitly configured transport."""

import smtplib
import ssl
from dataclasses import dataclass
from datetime import timedelta
from email.message import EmailMessage

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.orm import Session

from app.config.settings import get_settings
from app.mail.models import MailAttachment, MailMessage, MailRecipient
from app.mail.service import (
    MailConfigurationError,
    get_outbox_graph_service,
    mail_diagnostics,
)
from app.models import FutureContact, OutboxMessage, SMTPConfiguration, Volunteer
from app.models.core import OutboxSettings, utcnow
from app.services.email_addresses import EmailAddressError, validate_email_address
from app.services.mail_templates import AUTOMATIC, MANUAL
from app.services.participation import EventMailSnapshot

BATCH_LIMIT = 25
GUARDIAN_FORM_NAME = "Einwilligung-Blankoformular.pdf"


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


def _recipient_available():
    return or_(
        and_(
            OutboxMessage.future_contact_id.is_(None),
            OutboxMessage.volunteer_id.in_(
                select(Volunteer.id).where(Volunteer.anonymized_at.is_(None))
            ),
        ),
        and_(
            OutboxMessage.volunteer_id.is_(None),
            OutboxMessage.kind.in_(["future_opportunity", "contact_renewal"]),
            OutboxMessage.future_contact_id.in_(select(FutureContact.id)),
        ),
        and_(
            OutboxMessage.volunteer_id.is_(None),
            OutboxMessage.future_contact_id.is_(None),
            OutboxMessage.kind == "privacy_approval",
        ),
    )


@dataclass(frozen=True)
class ContactReservation:
    message_id: int
    message_key: str
    recipient: str
    rate_slot: int | None


def _reserve_delivery(
    db: Session,
    message_id: int,
    transport: str,
    *,
    automatic_only: bool,
    confirmation: EventMailSnapshot | None = None,
    contact_key: str | None = None,
    recipient: str | None = None,
) -> ContactReservation | None:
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
            _recipient_available(),
        )
        .values(attempted_at=utcnow(), attempted_via=transport, last_error=None)
    )
    if confirmation is not None:
        statement = statement.where(confirmation.matches_row())
    if automatic_only:
        statement = statement.where(
            OutboxMessage.delivery_mode == AUTOMATIC, OutboxMessage.last_error.is_(None)
        )
    contact_reservation = None
    if contact_key:
        from app.services.contact_mail import reserve_contact_submission
        from app.services.future_contacts import contact_policy

        contact_policy(db, lock=True)
        message = db.get(OutboxMessage, message_id, populate_existing=True)
        if (
            not message
            or message.contact_mail_key != contact_key
            or message.recipient_email != recipient
        ):
            db.rollback()
            raise MailDeliveryError("Die Kontaktnachricht ist nicht mehr verfügbar.")
        try:
            slot = reserve_contact_submission(db, message)
        except ValueError as exc:
            db.rollback()
            raise MailDeliveryError(str(exc)) from exc
        statement = statement.where(OutboxMessage.contact_mail_key == contact_key)
        contact_reservation = ContactReservation(
            message_id, contact_key, recipient, slot
        )
    else:
        statement = statement.where(OutboxMessage.future_contact_id.is_(None))
    reservation = db.execute(statement)
    if reservation.rowcount != 1:
        db.rollback()
        raise MailDeliveryError("Die Nachricht ist nicht zum Versand verfügbar.")
    db.commit()
    return contact_reservation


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


def _before_contact_handoff(db, reservation):
    if reservation is None:
        return
    from app.services.contact_mail import check_current_consent, update_rate_slot
    from app.services.future_contacts import contact_policy

    def current(policy):
        message = db.get(OutboxMessage, reservation.message_id, populate_existing=True)
        if (
            not message
            or message.contact_mail_key != reservation.message_key
            or message.recipient_email != reservation.recipient
        ):
            db.rollback()
            raise MailDeliveryError(
                "Die Einwilligung wurde zwischenzeitlich widerrufen."
            )
        check_current_consent(db, message, policy)
        return message

    try:
        # SMTP connection setup can outlast the rolling window. Re-admit at
        # handoff, committing a conservative stamp that also covers process loss.
        policy = contact_policy(db, lock=True)
        current(policy)
        if reservation.rate_slot is not None:
            now = utcnow()
            deadline = now + timedelta(seconds=15)
            update_rate_slot(
                db, policy, now, reservation.rate_slot, valid_until=deadline
            )
            db.commit()
            # Hold the same lock as consent changes through provider submission.
            policy = contact_policy(db, lock=True)
            current(policy)
            now = utcnow()
            if now > deadline:
                raise ValueError(
                    "Versandreservierung abgelaufen. Bitte erneut versuchen."
                )
            update_rate_slot(db, policy, now, reservation.rate_slot)
    except ValueError as exc:
        # Only release the prepared message. SQLite IDs may be reused after erasure.
        db.execute(
            update(OutboxMessage)
            .where(
                OutboxMessage.id == reservation.message_id,
                OutboxMessage.contact_mail_key == reservation.message_key,
            )
            .values(attempted_at=None, attempted_via=None)
        )
        db.commit()
        raise MailDeliveryError(str(exc)) from exc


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
        if message.kind == "guardian_consent" and message.blank_guardian_form:
            email.add_attachment(
                message.blank_guardian_form,
                maintype="application",
                subtype="pdf",
                filename=GUARDIAN_FORM_NAME,
            )
    except ValueError as exc:
        _record_invalid_message(db, message.id, "smtp", "invalid_message")
        raise MailDeliveryError("Ungültige E-Mail-Daten.") from exc

    confirmation = EventMailSnapshot.from_message(message, recipient)
    reservation = _reserve_delivery(
        db,
        message.id,
        "smtp",
        automatic_only=automatic_only,
        confirmation=confirmation,
        contact_key=message.contact_mail_key,
        recipient=recipient,
    )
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
            _before_contact_handoff(db, reservation)
            if confirmation and not confirmation.permits_handoff(db):
                raise MailDeliveryError(
                    "Die Nachricht ist für diese Anmeldung nicht mehr gültig."
                )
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
            attachments=(
                [
                    MailAttachment(
                        filename=GUARDIAN_FORM_NAME,
                        content_type="application/pdf",
                        content=message.blank_guardian_form,
                    )
                ]
                if message.kind == "guardian_consent" and message.blank_guardian_form
                else []
            ),
        )
    except MailConfigurationError as exc:
        raise MailDeliveryError("Ungültige Graph-Konfiguration.") from exc
    except ValueError as exc:
        _record_invalid_message(db, message.id, "graph", "invalid_message")
        raise MailDeliveryError("Ungültige E-Mail-Daten.") from exc

    confirmation = EventMailSnapshot.from_message(message, recipient)
    reservation = _reserve_delivery(
        db,
        message.id,
        "graph",
        automatic_only=automatic_only,
        confirmation=confirmation,
        contact_key=message.contact_mail_key,
        recipient=recipient,
    )
    try:
        _before_contact_handoff(db, reservation)
        if confirmation and not confirmation.permits_handoff(db):
            raise MailDeliveryError(
                "Die Nachricht ist für diese Anmeldung nicht mehr gültig."
            )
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
    if not recipient and message.volunteer_id is not None:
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
            _recipient_available(),
        )
        .order_by(OutboxMessage.id)
    )


def next_outbox_batch(db: Session) -> list[int]:
    return list(db.scalars(_pending_automatic_ids().limit(BATCH_LIMIT)))


def deliver_automatic_ids(
    db: Session, ids: list[int], transport: str, *, briefing_key: str | None = None
) -> int:
    if not transport_available(db, transport):
        return 0
    sent = 0
    for message_id in ids:
        message = db.get(OutboxMessage, message_id)
        if message is None or (
            briefing_key is not None
            and message.briefing_publication_key != briefing_key
        ):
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
