"""Platform metrics (ADR 0055): a small, fixed set of OpenTelemetry metrics about the
deployment's health, exported through the same seam as spans and logs. Off unless the operator
sets `PLATFORM_METRICS_ENABLED`.

Counters are incremented where the failing write commits, in the API and the worker. Gauges
come only from the API, from a snapshot a timer refreshes; a source that cannot be read leaves
its gauge without a point rather than a false zero. Nothing here raises into a request or task.
"""

from __future__ import annotations

import asyncio
import enum
import os
import time
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final

from backend.app.core import otel
from backend.app.core.config import Settings, get_settings
from backend.app.core.logging import get_logger
from backend.app.db.models import NOTIFICATION_CHANNEL_TYPES

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

log = get_logger(__name__)

METER_NAME: Final = "dataq.platform"
EXPOSED_RUN_STATUSES: Final = ("queued", "running")


class PlatformFailure(enum.StrEnum):
    """Why the platform, not a check, failed a run: the `reason` attribute's closed set."""

    DISPATCH_FAILED = "dispatch_failed"
    STUCK = "stuck"
    LOST_QUEUED = "lost_queued"
    NEVER_PICKED_UP = "never_picked_up"
    WORKER_LOST = "worker_lost"


_CHANNEL_TYPES: Final = frozenset(NOTIFICATION_CHANNEL_TYPES)


@dataclass(frozen=True)
class Snapshot:
    """What the gauges report. `None` means the source could not be read: no point."""

    taken_at: float  # time.monotonic()
    runs_active: Mapping[str, int] | None
    oldest_queued_age_s: float | None
    queue_depths: Mapping[str, int] | None
    beat_heartbeat_age_s: float | None


@dataclass
class _State:
    pid: int
    meter_provider: Any
    failures: Any
    deliveries: Any
    gauges: bool
    max_age_s: float


_state: _State | None = None
_snapshot: Snapshot | None = None
_broker_state: Callable[[], str] | None = None
_warned: set[str] = set()


def _warn_once(kind: str) -> None:
    if kind not in _warned:
        _warned.add(kind)
        log.warning("platform_metrics_failed", kind=kind, exc_info=True)


def _recovered(kind: str) -> None:
    _warned.discard(kind)


def configured() -> bool:
    return _state is not None and _state.pid == os.getpid()


def configure(
    service_name: str,
    settings: Settings | None = None,
    *,
    gauges: bool = False,
    broker_state: Callable[[], str] | None = None,
    metric_readers: Sequence[Any] | None = None,
) -> bool:
    """Build this process's provider; `gauges` only in the API. True when metrics are on.

    A forked child inherits its parent's provider; it gets its own, so its counts and its
    `service.instance.id` are never the parent's.
    """
    global _state, _broker_state
    if configured():
        return True
    settings = settings or get_settings()
    if not settings.platform_metrics_enabled and metric_readers is None:
        return False
    _state = None
    try:
        from opentelemetry.sdk.metrics import MeterProvider
        from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader

        interval_s = settings.platform_metrics_interval_s
        readers = list(metric_readers or ())
        if metric_readers is None:
            readers = [
                PeriodicExportingMetricReader(e, export_interval_millis=interval_s * 1000)
                for e in otel.build_metric_exporters(settings, cumulative=True)
            ]
        resource = otel.build_resource(service_name, instance_id=uuid.uuid4().hex)
        provider = MeterProvider(resource=resource, metric_readers=readers)
        meter = provider.get_meter(METER_NAME)
        failures = meter.create_counter(
            "dataq.runs.platform_failures",
            unit="{run}",
            description="Runs the platform failed: dispatch, the stuck-run reaper, a lost worker",
        )
        deliveries = meter.create_counter(
            "dataq.alerts.delivery_failures",
            unit="{delivery}",
            description="Run-alert destinations whose delivery failed",
        )
        if gauges:
            _broker_state = broker_state
            meter.create_observable_gauge(
                "dataq.runs.active",
                callbacks=[_observe_runs_active],
                unit="{run}",
                description="Queued and running runs, by status",
            )
            meter.create_observable_gauge(
                "dataq.runs.queued.oldest_age",
                callbacks=[_observe_oldest_queued],
                unit="s",
                description="Age of the oldest queued run nothing holds back; 0 when none",
            )
            meter.create_observable_gauge(
                "dataq.broker.queue.depth",
                callbacks=[_observe_queue_depth],
                unit="{message}",
                description="Messages waiting in each task queue",
            )
            meter.create_observable_gauge(
                "dataq.broker.reachable",
                callbacks=[_observe_broker],
                description="1 when the task broker answers, 0 when it does not",
            )
            meter.create_observable_gauge(
                "dataq.beat.heartbeat.age",
                callbacks=[_observe_beat],
                unit="s",
                description="Time since beat last recorded its heartbeat",
            )
        _state = _State(
            pid=os.getpid(),
            meter_provider=provider,
            failures=failures,
            deliveries=deliveries,
            gauges=gauges,
            max_age_s=3.0 * interval_s,
        )
        log.info("platform_metrics_configured", service_name=service_name, gauges=gauges)
        return True
    except Exception:
        log.warning("platform_metrics_setup_failed", service_name=service_name, exc_info=True)
        return False


def flush() -> None:
    if not configured():
        return
    try:
        _state.meter_provider.force_flush()  # type: ignore[union-attr]
    except Exception:
        _warn_once("flush")


def reset() -> None:
    """Shut this process's provider down and forget it (process exit, tests)."""
    global _state, _snapshot, _broker_state
    state, _state = _state, None
    _snapshot = None
    _broker_state = None
    _warned.clear()
    if state is None or state.pid != os.getpid():
        return
    try:
        state.meter_provider.shutdown()
    except Exception:
        log.warning("platform_metrics_shutdown_failed", exc_info=True)


def record_platform_failures(reason: PlatformFailure | str, count: int = 1) -> None:
    """Count `count` runs the platform failed, after the write that failed them committed."""
    if count <= 0 or not configured():
        return
    try:
        value = PlatformFailure(reason).value
    except ValueError:
        _warn_once("platform_failure_reason")
        return
    try:
        _state.failures.add(count, attributes={"reason": value})  # type: ignore[union-attr]
    except Exception:
        _warn_once("platform_failures")


def record_delivery_failures(counts: Mapping[str, int]) -> None:
    """Count failed run-alert deliveries per channel type, after their outcomes committed."""
    if not configured():
        return
    for channel_type, count in counts.items():
        if count <= 0:
            continue
        if channel_type not in _CHANNEL_TYPES:
            _warn_once("delivery_channel_type")
            continue
        try:
            _state.deliveries.add(  # type: ignore[union-attr]
                count, attributes={"channel_type": channel_type}
            )
        except Exception:
            _warn_once("delivery_failures")


# ─────────────────────────────── gauges (API only) ───────────────────────────────


def _fresh() -> Snapshot | None:
    snap = _snapshot
    if snap is None or _state is None:
        return None
    if time.monotonic() - snap.taken_at > _state.max_age_s:
        return None
    return snap


def _observation(value: float, attributes: Mapping[str, str] | None = None) -> Any:
    from opentelemetry.metrics import Observation

    return Observation(value, attributes=dict(attributes) if attributes else None)


def _observe_runs_active(_options: Any) -> Iterable[Any]:
    snap = _fresh()
    if snap is None or snap.runs_active is None:
        return []
    return [
        _observation(snap.runs_active.get(status, 0), {"status": status})
        for status in EXPOSED_RUN_STATUSES
    ]


def _observe_oldest_queued(_options: Any) -> Iterable[Any]:
    snap = _fresh()
    if snap is None or snap.oldest_queued_age_s is None:
        return []
    return [_observation(snap.oldest_queued_age_s)]


def _observe_queue_depth(_options: Any) -> Iterable[Any]:
    snap = _fresh()
    if snap is None or snap.queue_depths is None:
        return []
    return [_observation(depth, {"queue": name}) for name, depth in snap.queue_depths.items()]


def _observe_beat(_options: Any) -> Iterable[Any]:
    snap = _fresh()
    if snap is None or snap.beat_heartbeat_age_s is None:
        return []
    return [_observation(snap.beat_heartbeat_age_s)]


def _observe_broker(_options: Any) -> Iterable[Any]:
    probe = _broker_state
    if probe is None:
        return []
    try:
        state = probe()
    except Exception:
        _warn_once("broker_state")
        return []
    if state == "reachable":
        return [_observation(1)]
    if state == "unreachable":
        return [_observation(0)]
    return []


def take_snapshot(
    session: Session,
    *,
    redis_url: str,
    queue_names: Sequence[str],
    now: datetime | None = None,
) -> Snapshot:
    """Read every gauge's source; each one that fails is `None`, never a zero."""
    from sqlalchemy import func, select

    from backend.app.db.models import Run
    from backend.app.services import workspace_health_service

    moment = now or datetime.now(UTC)
    runs_active: dict[str, int] | None = None
    oldest: float | None = None
    try:
        rows = session.execute(
            select(Run.status, func.count())
            .where(Run.status.in_(EXPOSED_RUN_STATUSES))
            .group_by(Run.status)
        ).all()
        runs_active = {str(status): int(n) for status, n in rows}
        oldest_at = session.scalar(
            select(func.min(Run.created_at)).where(
                Run.status == "queued", Run.queued_reason.is_(None)
            )
        )
        oldest = max(0.0, (moment - oldest_at).total_seconds()) if oldest_at else 0.0
        _recovered("runs")
    except Exception:
        session.rollback()
        runs_active, oldest = None, None
        _warn_once("runs")

    beat_age: float | None = None
    try:
        beat_at = workspace_health_service.read_beat_heartbeat(session)
        beat_age = max(0.0, (moment - beat_at).total_seconds()) if beat_at else None
        _recovered("beat")
    except Exception:
        session.rollback()
        _warn_once("beat")

    depths, _reason = workspace_health_service.broker_queue_depths(redis_url, queue_names)
    queue_depths = {row.name: row.depth for row in depths} if depths is not None else None

    return Snapshot(
        taken_at=time.monotonic(),
        runs_active=runs_active,
        oldest_queued_age_s=oldest,
        queue_depths=queue_depths,
        beat_heartbeat_age_s=beat_age,
    )


def refresh_snapshot(session_factory: Callable[[], Session]) -> None:
    """One refresh, for the API's timer. Never raises."""
    global _snapshot
    from backend.app.worker.celery_app import MONITORED_QUEUE_NAMES

    try:
        with session_factory() as session:
            _snapshot = take_snapshot(
                session,
                redis_url=get_settings().redis_url,
                queue_names=MONITORED_QUEUE_NAMES,
            )
        _recovered("snapshot")
    except Exception:
        _warn_once("snapshot")


async def snapshot_loop(
    session_factory: Callable[[], Session], stop: asyncio.Event, interval_s: float
) -> None:
    """Refresh the snapshot every `interval_s` until `stop` is set, off the event loop."""
    while not stop.is_set():
        try:
            await asyncio.to_thread(refresh_snapshot, session_factory)
        except Exception:
            _warn_once("snapshot_loop")
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval_s)
        except TimeoutError:
            pass
