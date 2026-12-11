"""The last alert delivery outcome per suite destination (#2639): recorded on every publish,
read back by dedup and by the channel, health and MCP reads, swept when a channel is unlinked.

Every write here is fail-soft: losing the record must never lose the alert.
"""

from __future__ import annotations

import uuid
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, cast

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
    reason_text,
)
from backend.app.core import platform_metrics
from backend.app.core.logging import get_logger
from backend.app.db.models import (
    ChannelDelivery,
    NotificationChannel,
    Suite,
    SuiteNotificationChannel,
)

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
    platform_metrics.record_delivery_failures(
        Counter(row["channel_type"] for row in rows.values() if row["outcome"] == FAILED)
    )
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


#: A destination's standing. `never_attempted`: no alert has been due there since it was added
#: (or since this record began). `failed`: its last delivery failed and no later one succeeded.
#: `delivered`: its last real attempt went through (later repeats may have been `skipped`).
#: `skipped`: only skips are recorded, never a delivery (a failure closed as no longer configured).
DeliveryState = Literal["never_attempted", "delivered", "failed", "skipped"]


def _state(rows: Sequence[ChannelDelivery]) -> DeliveryState:
    if not rows:
        return "never_attempted"
    if any(row.outcome == FAILED for row in rows):
        return "failed"
    if any(row.delivered_at is not None for row in rows):
        return "delivered"
    return "skipped"


@dataclass(frozen=True)
class DestinationState:
    """One destination's standing for one suite."""

    state: DeliveryState
    attempted_at: datetime | None = None
    delivered_at: datetime | None = None
    outcome: str | None = None
    reason: str | None = None
    http_status: int | None = None


def suite_destination_states(
    session: Session, suite_id: uuid.UUID
) -> dict[tuple[str, uuid.UUID | None], DestinationState]:
    """The suite's recorded destinations keyed by ``(channel_type, channel_id)``. A destination
    absent from the result has no record: report it as ``never_attempted``.
    """
    rows = session.scalars(
        select(ChannelDelivery).where(ChannelDelivery.suite_id == suite_id, _still_linked())
    )
    return {
        (row.channel_type, row.channel_id): DestinationState(
            state=_state([row]),
            attempted_at=row.attempted_at,
            delivered_at=row.delivered_at,
            outcome=row.outcome,
            reason=row.reason,
            http_status=row.http_status,
        )
        for row in rows
    }


@dataclass(frozen=True)
class ChannelStanding:
    """A linked channel's delivery standing across every suite it is linked to."""

    state: DeliveryState
    last_attempted_at: datetime | None = None
    last_delivered_at: datetime | None = None
    #: Linked suites whose last delivery to this channel failed.
    failed_suite_count: int = 0
    last_failed_at: datetime | None = None
    last_failure_reason: str | None = None
    last_failure_http_status: int | None = None


def channel_standings(
    session: Session, channel_ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, ChannelStanding]:
    """Every listed channel's standing; one with no record reads ``never_attempted``."""
    ids = list(channel_ids)
    by_channel: dict[uuid.UUID, list[ChannelDelivery]] = {cid: [] for cid in ids}
    if ids:
        rows = session.scalars(
            select(ChannelDelivery).where(ChannelDelivery.channel_id.in_(ids), _still_linked())
        )
        for row in rows:
            if row.channel_id is not None:
                by_channel[row.channel_id].append(row)
    standings: dict[uuid.UUID, ChannelStanding] = {}
    for cid, rows_ in by_channel.items():
        failures = sorted(
            (r for r in rows_ if r.outcome == FAILED), key=lambda r: r.attempted_at, reverse=True
        )
        delivered = [r.delivered_at for r in rows_ if r.delivered_at is not None]
        standings[cid] = ChannelStanding(
            state=_state(rows_),
            last_attempted_at=max((r.attempted_at for r in rows_), default=None),
            last_delivered_at=max(delivered, default=None),
            failed_suite_count=len(failures),
            last_failed_at=failures[0].attempted_at if failures else None,
            last_failure_reason=failures[0].reason if failures else None,
            last_failure_http_status=failures[0].http_status if failures else None,
        )
    return standings


def workspace_delivery_view(standing: ChannelStanding) -> dict[str, Any]:
    """A channel's standing across its suites, as the REST and MCP reads return it."""
    return {
        "scope": "workspace",
        "state": standing.state,
        "last_attempted_at": standing.last_attempted_at,
        "last_delivered_at": standing.last_delivered_at,
        "failed_suite_count": standing.failed_suite_count,
        "last_failed_at": standing.last_failed_at,
        "last_failure_reason": standing.last_failure_reason,
        "last_failure_reason_text": reason_text(standing.last_failure_reason),
        "last_failure_http_status": standing.last_failure_http_status,
    }


def suite_delivery_view(state: DestinationState | None) -> dict[str, Any]:
    """One destination's standing for one suite, in the same shape; ``None`` (no record)
    reads ``never_attempted``.
    """
    state = state or DestinationState(state="never_attempted")
    failing = state.state == "failed"
    return {
        "scope": "suite",
        "state": state.state,
        "last_attempted_at": state.attempted_at,
        "last_delivered_at": state.delivered_at,
        "failed_suite_count": 1 if failing else 0,
        "last_failed_at": state.attempted_at if failing else None,
        "last_failure_reason": state.reason if failing else None,
        "last_failure_reason_text": reason_text(state.reason) if failing else None,
        "last_failure_http_status": state.http_status if failing else None,
    }


@dataclass(frozen=True)
class FailedDestination:
    """A destination whose last delivery failed for at least one suite. ``channel_id`` None
    groups the suites' own destinations of ``channel_type`` (their override or the shared
    workspace default). ``suite_*`` and the failure fields are the most recent failure's.
    """

    channel_type: str
    channel_id: uuid.UUID | None
    channel_name: str | None
    failed_suite_count: int
    last_failed_at: datetime
    suite_id: uuid.UUID
    suite_name: str
    reason: str | None
    http_status: int | None


def list_failed_destinations(session: Session) -> list[FailedDestination]:
    """Every destination with an unresolved failed delivery, most recent failure first."""
    rows = session.execute(
        select(ChannelDelivery, Suite.name, NotificationChannel.name)
        .join(Suite, Suite.id == ChannelDelivery.suite_id)
        .outerjoin(NotificationChannel, NotificationChannel.id == ChannelDelivery.channel_id)
        .where(ChannelDelivery.outcome == FAILED, _still_linked())
        .order_by(ChannelDelivery.attempted_at.desc(), ChannelDelivery.id)
    ).all()
    grouped: dict[tuple[str, uuid.UUID | None], list[tuple[ChannelDelivery, str, str | None]]] = {}
    for row, suite_name, channel_name in rows:
        grouped.setdefault((row.channel_type, row.channel_id), []).append(
            (row, suite_name, channel_name)
        )
    result: list[FailedDestination] = []
    for (channel_type, channel_id), members in grouped.items():
        latest, suite_name, channel_name = members[0]
        result.append(
            FailedDestination(
                channel_type=channel_type,
                channel_id=channel_id,
                channel_name=channel_name,
                failed_suite_count=len(members),
                last_failed_at=latest.attempted_at,
                suite_id=latest.suite_id,
                suite_name=suite_name,
                reason=latest.reason,
                http_status=latest.http_status,
            )
        )
    return result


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
