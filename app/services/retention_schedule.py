"""Periodic command; saving or migrating a policy does not run it."""

import asyncio
import logging
import time
from datetime import timedelta

from sqlalchemy import select

from app.database.session import get_session_factory, reserve_sqlite_writer
from app.models.core import Event, RetentionPolicy, utcnow
from app.services.briefing_mail import process_briefing_outbox
from app.services.contact_schedule import process_contact_schedule
from app.services.mail_delivery import deliver_automatic_ids, outbox_transport
from app.services.retention import (
    BATCH_SIZE,
    RULES,
    apply_scope,
    archived_by,
    deletion_scope,
)
from app.services.retention_notifications import queue_approval

logger = logging.getLogger(__name__)


def _automatic_events(db, policy, now):
    # A provider hold or an external file in one event must not indefinitely
    # retain data in unrelated events behind it in the queue.
    due = select(Event.id).where(archived_by(now - timedelta(days=policy.days)))
    through = db.scalar(due.order_by(Event.id.desc()).limit(1))
    after = erased = held = 0
    while through is not None and after < through and erased < BATCH_SIZE:
        ids = list(
            db.scalars(
                due.where(Event.id > after, Event.id <= through)
                .order_by(Event.id)
                .limit(BATCH_SIZE - erased)
            )
        )
        if not ids:
            break
        for ident in ids:
            scope = deletion_scope(
                db, "rule", "events", now=now, lock=True, due_event_id=ident
            )
            if scope.blockers or scope.review_files:
                held += 1
            elif scope.counts:
                apply_scope(db, scope, actor="automatic")
                erased += 1
        after = ids[-1]
    if held:
        logger.warning("%d archived events need operator review.", held)


def run_rule(db, kind, now=None):
    """Serialize competing runners and determine eligibility in this transaction."""
    reserve_sqlite_writer(db)
    policy = db.scalar(
        select(RetentionPolicy).where(RetentionPolicy.kind == kind).with_for_update()
    )
    if policy is None or policy.mode not in {"confirm", "automatic"}:
        return None
    if kind == "events" and policy.mode == "automatic":
        _automatic_events(db, policy, now or utcnow())
        return None
    scope = deletion_scope(db, "rule", kind, lock=True, now=now)
    if not scope.counts:
        policy.notified_scope = None
    elif policy.mode == "confirm":
        if scope.digest != policy.notified_scope:
            message = queue_approval(
                db, policy.recipient, f"/admin/datenschutz/regeln/{kind}"
            )
            policy.notified_scope = scope.digest
            return message.id
    elif scope.blockers or scope.review_files:
        logger.warning("Retention %s needs operator review.", kind)
    else:
        apply_scope(db, scope, actor="automatic")
    return None


def main():
    sessions = get_session_factory()
    failures = 0
    for kind in RULES:
        try:
            with sessions.begin() as db:
                message_id = run_rule(db, kind)
            if message_id:
                with sessions() as db:
                    deliver_automatic_ids(db, [message_id], outbox_transport(db))
        except Exception:
            # SQL exceptions can include message content/addresses in their parameters.
            logger.error(
                "Retention %s failed. Check the rule and database availability.", kind
            )
            failures += 1
    try:
        # The contact scheduler manages its own commits and isolated deliveries.
        with sessions() as db:
            process_contact_schedule(db)
    except Exception:
        logger.error(
            "Contact scheduling failed. Check the rule and database availability."
        )
        failures += 1
    try:
        # Resume interrupted publication batches. The query requires an explicit
        # publication receipt and excludes attempted, failed and manual messages.
        with sessions() as db:
            process_briefing_outbox(db)
    except Exception:
        logger.error("Briefing delivery failed. Check the outbox and database.")
        failures += 1
    return failures


async def hourly_loop(stop: asyncio.Event):
    """Wait for a clock tick; startup and deployment never trigger a run."""
    while not stop.is_set():
        delay = 3600 - time.time() % 3600
        try:
            await asyncio.wait_for(stop.wait(), timeout=delay)
        except TimeoutError:
            await asyncio.to_thread(main)


if __name__ == "__main__":
    raise SystemExit(main())
