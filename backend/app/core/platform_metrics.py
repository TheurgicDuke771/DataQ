"""Platform metrics (ADR 0055): a small, fixed set of OpenTelemetry metrics about the
deployment's health, exported through the same seam as spans and logs. Off unless the operator
sets `PLATFORM_METRICS_ENABLED`.

Counters are incremented where the failing write commits, in the API and the worker. Gauges
come only from the API, from a snapshot a timer refreshes; a source that cannot be read leaves
its gauge without a point rather than a false zero. Nothing here raises into a request or task.
"""

from __future__ import annotations

import asyncio
import contextlib
import enum
import os
import time
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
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

#: A failing kind logs at once, then at most once per interval with the count it held back.
_WARN_EVERY_S: Final = 600.0
_warned: dict[str, tuple[float, int]] = {}
_warned_pid = os.getpid()


def _warn(kind: str, *, exc_info: bool = True, **context: Any) -> None:
    global _warned_pid
    if _warned_pid != os.getpid():  # a forked child starts its own count
        _warned.clear()
        _warned_pid = os.getpid()
    now = time.monotonic()
    last = _warned.get(kind)
    if last is not None and now - last[0] < _WARN_EVERY_S:
        _warned[kind] = (last[0], last[1] + 1)
        return
    _warned[kind] = (now, 0)
    log.warning(
        "platform_metrics_failed",
        kind=kind,
        suppressed=last[1] if last else 0,
        exc_info=exc_info,
        **context,
    )


def _recovered(kind: str) -> None:
    """The next failure of this kind logs at once."""
    _warned.pop(kind, None)


def _owned_by(pid: int, exporter: Any) -> Any:
    """Wrap `exporter` so only process `pid` exports through it. The SDK restarts an
    inherited reader's thread in a forked child, which would send the parent's counts again.
    """
    from opentelemetry.sdk.metrics.export import MetricExporter, MetricExportResult

    class _Owned(MetricExporter):  # type: ignore[misc]  # untyped SDK base
        def __init__(self) -> None:
            super().__init__(
                preferred_temporality=exporter._preferred_temporality,
                preferred_aggregation=exporter._preferred_aggregation,
            )

        def export(self, metrics_data: Any, timeout_millis: float = 10_000, **kwargs: Any) -> Any:
            if os.getpid() != pid:
                return MetricExportResult.SUCCESS
            return exporter.export(metrics_data, timeout_millis=timeout_millis, **kwargs)

        def force_flush(self, timeout_millis: float = 10_000) -> bool:
            if os.getpid() != pid:
                return True
            return bool(exporter.force_flush(timeout_millis=timeout_millis))

        def shutdown(self, timeout_millis: float = 30_000, **kwargs: Any) -> None:
            if os.getpid() != pid:
                return
            exporter.shutdown(timeout_millis=timeout_millis, **kwargs)

    return _Owned()


def configured() -> bool:
    return _state is not None and _state.pid == os.getpid()


def configure(
    service_name: str,
    settings: Settings | None = None,
    *,
    gauges: bool = False,
    broker_state: Callable[[], str] | None = None,
    metric_readers: Sequence[Any] | None = None,
    metric_exporters: Sequence[Any] | None = None,
) -> bool:
    """Build this process's provider; `gauges` only in the API. True when metrics are on.

    A forked child inherits its parent's provider; it gets its own, so its counts and its
    `service.instance.id` are never the parent's.
    """
    global _state, _broker_state
    if configured():
        return True
    settings = settings or get_settings()
    injected = metric_readers is not None or metric_exporters is not None
    if not settings.platform_metrics_enabled and not injected:
        return False
    _state = None
    try:
        from opentelemetry.sdk.metrics import MeterProvider
        from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader

        interval_s = settings.platform_metrics_interval_s
        readers = list(metric_readers or ())
        if metric_readers is None:
            exporters = (
                metric_exporters
                if metric_exporters is not None
                else otel.build_metric_exporters(settings, cumulative=True)
            )
            pid = os.getpid()
            readers = [
                PeriodicExportingMetricReader(
                    _owned_by(pid, e), export_interval_millis=interval_s * 1000
                )
                for e in exporters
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
        # The operator turned them on: their absence is an error, not a warning.
        log.error("platform_metrics_setup_failed", service_name=service_name, exc_info=True)
        return False


def flush() -> None:
    if not configured():
        return
    try:
        flushed = _state.meter_provider.force_flush()  # type: ignore[union-attr]
    except Exception:
        _warn("flush")
        return
    if flushed is False:
        _warn("flush", exc_info=False, reason="timed out")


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
        _warn("platform_failure_reason", exc_info=False, value=str(reason)[:64])
        return
    try:
        _state.failures.add(count, attributes={"reason": value})  # type: ignore[union-attr]
        _recovered("platform_failures")
    except Exception:
        _warn("platform_failures")


def record_delivery_failures(counts: Mapping[str, int]) -> None:
    """Count failed run-alert deliveries per channel type, after their outcomes committed."""
    if not configured():
        return
    for channel_type, count in counts.items():
        if count <= 0:
            continue
        if channel_type not in _CHANNEL_TYPES:
            _warn("delivery_channel_type", exc_info=False, value=str(channel_type)[:64])
            continue
        try:
            _state.deliveries.add(  # type: ignore[union-attr]
                count, attributes={"channel_type": channel_type}
            )
            _recovered("delivery_failures")
        except Exception:
            _warn("delivery_failures")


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
        _recovered("broker_state")
    except Exception:
        _warn("broker_state")
        return []
    if state == "reachable":
        return [_observation(1)]
    if state == "unreachable":
        return [_observation(0)]
    return []


def _rollback(session: Session) -> None:
    with contextlib.suppress(Exception):
        session.rollback()


def _unknown() -> Snapshot:
    return Snapshot(
        taken_at=time.monotonic(),
        runs_active=None,
        oldest_queued_age_s=None,
        queue_depths=None,
        beat_heartbeat_age_s=None,
    )


def take_snapshot(
    session: Session,
    *,
    redis_url: str,
    queue_names: Sequence[str],
    now: datetime | None = None,
) -> Snapshot:
    """Read every gauge's source; each one that fails is `None`, never a zero. Ages are
    measured against the database's clock, which wrote the timestamps, not this host's."""
    from sqlalchemy import func, select

    from backend.app.db.models import Run
    from backend.app.services import workspace_health_service

    moment: datetime | None = now
    runs_active: dict[str, int] | None = None
    oldest: float | None = None
    try:
        if moment is None:
            moment = session.scalar(select(func.now()))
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
        oldest = max(0.0, (moment - oldest_at).total_seconds()) if oldest_at and moment else 0.0
        _recovered("runs")
    except Exception:
        _rollback(session)
        runs_active, oldest = None, None
        _warn("runs")

    beat_age: float | None = None
    if moment is not None:
        try:
            beat_at = workspace_health_service.read_beat_heartbeat(session)
            beat_age = max(0.0, (moment - beat_at).total_seconds()) if beat_at else None
            _recovered("beat")
        except Exception:
            _rollback(session)
            _warn("beat")

    depths, reason = workspace_health_service.broker_queue_depths(
        redis_url, queue_names, log_failure=False
    )
    queue_depths: dict[str, int] | None = None
    if depths is None:
        _warn("queue_depth", exc_info=False, reason=reason)
    else:
        queue_depths = {row.name: row.depth for row in depths}
        _recovered("queue_depth")

    return Snapshot(
        taken_at=time.monotonic(),
        runs_active=runs_active,
        oldest_queued_age_s=oldest,
        queue_depths=queue_depths,
        beat_heartbeat_age_s=beat_age,
    )


def refresh_snapshot(session_factory: Callable[[], Session]) -> None:
    """One refresh, for the API's timer. Never raises; a refresh that fails reports every
    gauge unknown at once rather than the last values."""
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
        _snapshot = _unknown()
        _warn("snapshot")


async def snapshot_loop(
    session_factory: Callable[[], Session], stop: asyncio.Event, interval_s: float
) -> None:
    """Refresh the snapshot every `interval_s` until `stop` is set, on a thread of its own.
    One refresh at a time: one that outlasts the interval is reported and not stacked."""
    from concurrent.futures import ThreadPoolExecutor

    loop = asyncio.get_running_loop()
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="platform-metrics")
    pending: asyncio.Future[None] | None = None
    try:
        while not stop.is_set():
            if pending is None or pending.done():
                pending = loop.run_in_executor(executor, refresh_snapshot, session_factory)
            done, _ = await asyncio.wait({pending}, timeout=interval_s)
            if not done:
                _warn("snapshot_timeout", exc_info=False, after_s=interval_s)
                continue  # the slow refresh keeps its slot; the gauges age out meanwhile
            _recovered("snapshot_timeout")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=interval_s)
    finally:
        executor.shutdown(wait=False, cancel_futures=True)
