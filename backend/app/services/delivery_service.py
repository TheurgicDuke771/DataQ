"""The last alert delivery outcome per suite destination (#2639): recorded on every publish,
read back by dedup, swept when a channel is unlinked.

Every write here is fail-soft: losing the record must never lose the alert.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any, cast

from sqlalchemy import and_, delete, exists, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session

from backend.app.alerting.delivery import (
    DELIVERED,
    FAILED,
    SKIPPED,
    DeliveryOutcome,
    DeliveryReason,
    Destination,
)
from backend.app.core.logging import get_logger
from backend.app.db.models import ChannelDelivery, SuiteNotificationChannel

log = get_logger(__name__)


def _still_linked() -> Any:
    """A row whose destination still belongs to the suite: its own destination, or a channel
    that is still linked to it.
    """
    return or_(
        ChannelDelivery.channel_id.is_(None),
        exists().where(
            SuiteNotificationChannel.suite_id == ChannelDelivery.suite_id,
            SuiteNotificationChannel.channel_id == ChannelDelivery.channel_id,
        ),
    )


def record_outcomes(
    session: Session,
    *,
    suite_id: uuid.UUID,
    run_id: uuid.UUID | None,
    outcomes: Iterable[DeliveryOutcome],
) -> None:
    """Overwrite each destination's last outcome with this attempt's; keep the time it last
    accepted an alert. Commits. Never raises.
    """
    now = datetime.now(UTC)
    rows: dict[tuple[str, str], dict[str, Any]] = {}
    for outcome in outcomes:
        dest = outcome.destination
        rows[(dest.channel_type, dest.key)] = {
            "suite_id": suite_id,
            "channel_type": dest.channel_type,
            "channel_id": dest.channel_id,
            "destination_key": dest.key,
            "run_id": run_id,
            "outcome": outcome.status,
            "reason": outcome.reason.value if outcome.reason is not None else None,
            "http_status": outcome.http_status,
            "attempted_at": now,
            "delivered_at": now if outcome.status == DELIVERED else None,
        }
    if not rows:
        return
    try:
        stmt = insert(ChannelDelivery).values(list(rows.values()))
        stmt = stmt.on_conflict_do_update(
            constraint="uq_channel_deliveries_destination",
            set_={
                "channel_id": stmt.excluded.channel_id,
                "run_id": stmt.excluded.run_id,
                "outcome": stmt.excluded.outcome,
                "reason": stmt.excluded.reason,
                "http_status": stmt.excluded.http_status,
                "attempted_at": stmt.excluded.attempted_at,
                "delivered_at": func.coalesce(
                    stmt.excluded.delivered_at, ChannelDelivery.delivered_at
                ),
            },
        )
        with session.begin_nested():
            session.execute(stmt)
        session.commit()
    except Exception:
        log.exception("delivery_outcome_record_failed", suite_id=str(suite_id))
        return
    failed = sum(1 for row in rows.values() if row["outcome"] == FAILED)
    if failed:
        log.warning(
            "alert_delivery_failed", suite_id=str(suite_id), run_id=str(run_id), failed=failed
        )


def failed_destinations(session: Session, suite_id: uuid.UUID) -> frozenset[Destination]:
    """The suite's destinations whose last delivery failed and that still belong to it. Read
    by dedup; on a read error, none (the pre-#2639 rule), so an alert is never lost to it.
    """
    try:
        with session.begin_nested():
            rows = session.execute(
                select(ChannelDelivery.channel_type, ChannelDelivery.channel_id).where(
                    ChannelDelivery.suite_id == suite_id,
                    ChannelDelivery.outcome == FAILED,
                    _still_linked(),
                )
            ).all()
    except Exception:
        log.exception("delivery_outcome_read_failed", suite_id=str(suite_id))
        return frozenset()
    return frozenset(Destination(channel_type, channel_id) for channel_type, channel_id in rows)


def mark_repeat_skipped(session: Session, *, suite_id: uuid.UUID, run_id: uuid.UUID) -> None:
    """Record a repeat alert as skipped at every destination of the suite that has a record
    and whose last delivery did not fail. Commits. Never raises.
    """
    stmt = (
        update(ChannelDelivery)
        .where(ChannelDelivery.suite_id == suite_id, ChannelDelivery.outcome != FAILED)
        .values(
            outcome=SKIPPED,
            reason=DeliveryReason.REPEAT.value,
            http_status=None,
            run_id=run_id,
            attempted_at=datetime.now(UTC),
        )
    )
    try:
        with session.begin_nested():
            session.execute(stmt)
        session.commit()
    except Exception:
        log.exception("delivery_outcome_record_failed", suite_id=str(suite_id))


def purge_unlinked(session: Session) -> int:
    """Delete the records of channels no longer linked to their suite. A suite's or channel's
    deletion already removes its rows (cascade), so with this the table holds at most one row
    per suite per destination it has now.
    """
    result = cast(
        CursorResult[Any],
        session.execute(
            delete(ChannelDelivery).where(
                and_(ChannelDelivery.channel_id.is_not(None), ~_still_linked())
            )
        ),
    )
    session.commit()
    deleted = max(result.rowcount or 0, 0)
    if deleted:
        log.info("channel_deliveries_purged", deleted=deleted)
    return deleted
