"""The API's platform-metrics snapshot (ADR 0055): reads each gauge's source on a timer, off
the event loop, and hands the result to `core.platform_metrics`, whose callbacks only read it.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend.app.core import platform_metrics
from backend.app.core.config import get_settings
from backend.app.db.models import Run
from backend.app.services import workspace_health_service


def _rollback(session: Session) -> None:
    with contextlib.suppress(Exception):
        session.rollback()


def take_snapshot(
    session: Session,
    *,
    redis_url: str,
    queue_names: Sequence[str],
    now: datetime | None = None,
) -> platform_metrics.Snapshot:
    """Read every gauge's source; each one that fails is `None`, never a zero. Ages are
    measured against the database's clock, which wrote the timestamps, not this host's."""
    warn, recovered = platform_metrics.warn_failure, platform_metrics.failure_recovered
    moment: datetime | None = now
    runs_active: dict[str, int] | None = None
    oldest: float | None = None
    try:
        if moment is None:
            moment = session.scalar(select(func.now()))
        rows = session.execute(
            select(Run.status, func.count())
            .where(Run.status.in_(platform_metrics.EXPOSED_RUN_STATUSES))
            .group_by(Run.status)
        ).all()
        runs_active = {str(status): int(n) for status, n in rows}
        oldest_at = session.scalar(
            select(func.min(Run.created_at)).where(
                Run.status == "queued", Run.queued_reason.is_(None)
            )
        )
        oldest = max(0.0, (moment - oldest_at).total_seconds()) if oldest_at and moment else 0.0
        recovered("runs")
    except Exception:
        _rollback(session)
        runs_active, oldest = None, None
        warn("runs")

    beat_age: float | None = None
    if moment is not None:
        try:
            beat_at = workspace_health_service.read_beat_heartbeat(session)
            beat_age = max(0.0, (moment - beat_at).total_seconds()) if beat_at else None
            recovered("beat")
        except Exception:
            _rollback(session)
            warn("beat")

    depths, reason = workspace_health_service.broker_queue_depths(
        redis_url, queue_names, log_failure=False
    )
    queue_depths: dict[str, int] | None = None
    if depths is None:
        warn("queue_depth", exc_info=False, reason=reason)
    else:
        queue_depths = {row.name: row.depth for row in depths}
        recovered("queue_depth")

    return platform_metrics.Snapshot(
        taken_at=time.monotonic(),
        runs_active=runs_active,
        oldest_queued_age_s=oldest,
        queue_depths=queue_depths,
        beat_heartbeat_age_s=beat_age,
    )


def refresh_snapshot(session_factory: Callable[[], Session]) -> None:
    """One refresh, for the API's timer. Never raises; a refresh that fails reports every
    gauge unknown at once rather than the last values."""
    from backend.app.worker.celery_app import MONITORED_QUEUE_NAMES

    try:
        with session_factory() as session:
            snapshot = take_snapshot(
                session,
                redis_url=get_settings().redis_url,
                queue_names=MONITORED_QUEUE_NAMES,
            )
        platform_metrics.set_snapshot(snapshot)
        platform_metrics.failure_recovered("snapshot")
    except Exception:
        platform_metrics.set_snapshot(platform_metrics.unknown_snapshot())
        platform_metrics.warn_failure("snapshot")


async def snapshot_loop(
    session_factory: Callable[[], Session], stop: asyncio.Event, interval_s: float
) -> None:
    """Refresh the snapshot every `interval_s` until `stop` is set, on a thread of its own.
    One refresh at a time: one that outlasts the interval is reported and not stacked."""
    loop = asyncio.get_running_loop()
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="platform-metrics")
    pending: asyncio.Future[None] | None = None
    try:
        while not stop.is_set():
            if pending is None or pending.done():
                pending = loop.run_in_executor(executor, refresh_snapshot, session_factory)
            done, _ = await asyncio.wait({pending}, timeout=interval_s)
            if not done:
                platform_metrics.warn_failure(
                    "snapshot_timeout", exc_info=False, after_s=interval_s
                )
                continue  # the slow refresh keeps its slot; the gauges age out meanwhile
            platform_metrics.failure_recovered("snapshot_timeout")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=interval_s)
    finally:
        executor.shutdown(wait=False, cancel_futures=True)
