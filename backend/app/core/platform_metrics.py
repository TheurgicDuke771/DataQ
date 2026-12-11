"""Platform metrics (ADR 0055): a small, fixed set of OpenTelemetry metrics about the
deployment's health, exported through the same seam as spans and logs. Off unless the operator
sets `PLATFORM_METRICS_ENABLED`.

Counters are incremented where the failing write commits, in the API and the worker. Gauges
come only from the API, from a snapshot a timer refreshes; a source that cannot be read leaves
its gauge without a point rather than a false zero. Nothing here raises into a request or task.
"""

from __future__ import annotations

import enum
import os
import time
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from backend.app.core import otel
from backend.app.core.config import Settings, get_settings
from backend.app.core.logging import get_logger
from backend.app.db.models import NOTIFICATION_CHANNEL_TYPES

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


def warn_failure(kind: str, *, exc_info: bool = True, **context: Any) -> None:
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


def failure_recovered(kind: str) -> None:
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
    _warned.clear()  # a forked child starts its own counts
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
        warn_failure("flush")
        return
    if flushed is False:
        warn_failure("flush", exc_info=False, reason="timed out")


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
        warn_failure("platform_failure_reason", exc_info=False, value=str(reason)[:64])
        return
    try:
        _state.failures.add(count, attributes={"reason": value})  # type: ignore[union-attr]
        failure_recovered("platform_failures")
    except Exception:
        warn_failure("platform_failures")


def record_delivery_failures(counts: Mapping[str, int]) -> None:
    """Count failed run-alert deliveries per channel type, after their outcomes committed."""
    if not configured():
        return
    for channel_type, count in counts.items():
        if count <= 0:
            continue
        if channel_type not in _CHANNEL_TYPES:
            warn_failure("delivery_channel_type", exc_info=False, value=str(channel_type)[:64])
            continue
        try:
            _state.deliveries.add(  # type: ignore[union-attr]
                count, attributes={"channel_type": channel_type}
            )
            failure_recovered("delivery_failures")
        except Exception:
            warn_failure("delivery_failures")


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
        failure_recovered("broker_state")
    except Exception:
        warn_failure("broker_state")
        return []
    if state == "reachable":
        return [_observation(1)]
    if state == "unreachable":
        return [_observation(0)]
    return []


def unknown_snapshot() -> Snapshot:
    """Every source unread: the gauges report no point."""
    return Snapshot(
        taken_at=time.monotonic(),
        runs_active=None,
        oldest_queued_age_s=None,
        queue_depths=None,
        beat_heartbeat_age_s=None,
    )


def set_snapshot(snapshot: Snapshot | None) -> None:
    """What the gauges report until the next refresh (`services.platform_snapshot`)."""
    global _snapshot
    _snapshot = snapshot
