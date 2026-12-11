"""Platform metrics (ADR 0055): the closed sets, unknown-is-absent, and each counting site."""

from __future__ import annotations

import os
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from backend.app.alerting.delivery import (
    DeliveryReason,
    Destination,
    delivered,
    failed,
)
from backend.app.core import otel, platform_metrics
from backend.app.core.config import Settings
from backend.app.core.platform_metrics import PlatformFailure, Snapshot
from backend.app.db.models import Run
from backend.app.services import (
    delivery_service,
    platform_snapshot,
    run_dispatch,
    run_service,
    schedule_dispatch,
    workspace_health_service,
)
from backend.tests.services.test_run_reaper import NOW as REAPER_NOW
from backend.tests.services.test_run_reaper import _run, _suite
from backend.tests.worker.test_schedule_dispatch_batched import NOW as SCHEDULE_NOW
from backend.tests.worker.test_schedule_dispatch_batched import _schedules
from backend.tests.worker.test_schedule_dispatch_batched import _suite as _schedule_suite


@pytest.fixture
def reader() -> Iterator[Any]:
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader

    platform_metrics.reset()
    r = InMemoryMetricReader()
    assert platform_metrics.configure(
        "test", gauges=True, broker_state=lambda: "reachable", metric_readers=[r]
    )
    yield r
    platform_metrics.reset()


def _points(reader: Any) -> dict[str, list[tuple[dict[str, Any], float]]]:
    data = reader.get_metrics_data()
    out: dict[str, list[tuple[dict[str, Any], float]]] = {}
    if data is None:
        return out
    for rm in data.resource_metrics:
        for sm in rm.scope_metrics:
            for metric in sm.metrics:
                out.setdefault(metric.name, []).extend(
                    (dict(p.attributes or {}), p.value) for p in metric.data.data_points
                )
    return out


def _counter(reader: Any, name: str) -> dict[str, float]:
    return {next(iter(attrs.values())): value for attrs, value in _points(reader).get(name, [])}


def _snapshot(**overrides: Any) -> Snapshot:
    values: dict[str, Any] = {
        "taken_at": time.monotonic(),
        "runs_active": {"queued": 2},
        "oldest_queued_age_s": 30.0,
        "queue_depths": {"celery": 4, "llm": 0},
        "beat_heartbeat_age_s": 12.0,
    }
    values.update(overrides)
    return Snapshot(**values)


# ─────────────────────────────── switch and setup ───────────────────────────────


def test_off_by_default_builds_nothing() -> None:
    platform_metrics.reset()
    assert platform_metrics.configure("test", Settings()) is False
    assert not platform_metrics.configured()
    platform_metrics.record_platform_failures(PlatformFailure.STUCK)  # a no-op, never raises


def test_enabled_without_a_destination_refuses_to_boot() -> None:
    with pytest.raises(ValueError, match="PLATFORM_METRICS_ENABLED requires"):
        Settings(
            platform_metrics_enabled=True,
            otel_exporter_otlp_endpoint=None,
            applicationinsights_connection_string=None,
        )


def test_the_otlp_exporter_stays_cumulative_whatever_the_environment_prefers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from opentelemetry.sdk.metrics import Counter, ObservableGauge
    from opentelemetry.sdk.metrics.export import AggregationTemporality

    monkeypatch.setenv("OTEL_EXPORTER_OTLP_METRICS_TEMPORALITY_PREFERENCE", "delta")
    settings = Settings(otel_exporter_otlp_endpoint="http://collector:4318")
    (pinned,) = otel.build_metric_exporters(settings, cumulative=True)
    (default,) = otel.build_metric_exporters(settings)
    for kind in (Counter, ObservableGauge):
        assert pinned._preferred_temporality[kind] == AggregationTemporality.CUMULATIVE
    assert default._preferred_temporality[Counter] == AggregationTemporality.DELTA


def test_each_process_names_itself(reader: Any) -> None:
    platform_metrics.record_platform_failures(PlatformFailure.STUCK)
    resource = reader.get_metrics_data().resource_metrics[0].resource.attributes
    assert resource["service.name"] == "test"
    assert len(str(resource["service.instance.id"])) == 32


def test_a_forked_child_builds_its_own_provider(
    reader: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Inherited state would export the parent's counts under the parent's instance id."""
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader

    platform_metrics.record_platform_failures(PlatformFailure.STUCK)
    parent = reader.get_metrics_data().resource_metrics[0].resource.attributes
    real_pid = os.getpid()
    monkeypatch.setattr(os, "getpid", lambda: real_pid + 1)
    assert not platform_metrics.configured()

    child_reader = InMemoryMetricReader()
    assert platform_metrics.configure("test", metric_readers=[child_reader])
    platform_metrics.record_platform_failures(PlatformFailure.WORKER_LOST)

    child = child_reader.get_metrics_data().resource_metrics[0].resource.attributes
    assert child["service.instance.id"] != parent["service.instance.id"]
    assert _counter(child_reader, "dataq.runs.platform_failures") == {"worker_lost": 1}


# ─────────────────────────────── counters ───────────────────────────────


def test_counters_carry_only_closed_set_attributes(reader: Any) -> None:
    platform_metrics.record_platform_failures(PlatformFailure.LOST_QUEUED, 2)
    platform_metrics.record_platform_failures("worker_lost")
    platform_metrics.record_platform_failures("Traceback: secret@example.com")
    platform_metrics.record_platform_failures(PlatformFailure.STUCK, 0)
    platform_metrics.record_delivery_failures(
        {"slack": 2, "https://hooks.example/abc": 1, "teams": 0}
    )

    assert _counter(reader, "dataq.runs.platform_failures") == {
        "lost_queued": 2,
        "worker_lost": 1,
    }
    assert _counter(reader, "dataq.alerts.delivery_failures") == {"slack": 2}


def test_a_broken_instrument_never_raises(reader: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    class _Boom:
        def add(self, *_a: Any, **_k: Any) -> None:
            raise RuntimeError("exporter gone")

    assert platform_metrics._state is not None
    monkeypatch.setattr(platform_metrics._state, "failures", _Boom())
    monkeypatch.setattr(platform_metrics._state, "deliveries", _Boom())
    platform_metrics.record_platform_failures(PlatformFailure.STUCK)
    platform_metrics.record_delivery_failures({"email": 1})


# ─────────────────────────────── gauges ───────────────────────────────


def test_no_snapshot_means_no_point_not_zero(reader: Any) -> None:
    points = _points(reader)
    for name in (
        "dataq.runs.active",
        "dataq.runs.queued.oldest_age",
        "dataq.broker.queue.depth",
        "dataq.beat.heartbeat.age",
    ):
        assert points.get(name, []) == [], name


def test_a_known_zero_is_reported_for_both_statuses(reader: Any) -> None:
    platform_metrics._snapshot = _snapshot()
    points = _points(reader)
    assert sorted((a["status"], v) for a, v in points["dataq.runs.active"]) == [
        ("queued", 2),
        ("running", 0),
    ]
    assert points["dataq.runs.queued.oldest_age"] == [({}, 30.0)]
    assert sorted((a["queue"], v) for a, v in points["dataq.broker.queue.depth"]) == [
        ("celery", 4),
        ("llm", 0),
    ]
    assert points["dataq.beat.heartbeat.age"] == [({}, 12.0)]
    assert points["dataq.broker.reachable"] == [({}, 1)]


def test_each_unreadable_source_is_absent_on_its_own(reader: Any) -> None:
    platform_metrics._snapshot = _snapshot(
        runs_active=None, oldest_queued_age_s=None, beat_heartbeat_age_s=None
    )
    points = _points(reader)
    assert points.get("dataq.runs.active", []) == []
    assert points.get("dataq.runs.queued.oldest_age", []) == []
    assert points.get("dataq.beat.heartbeat.age", []) == []
    assert len(points["dataq.broker.queue.depth"]) == 2


def test_a_stale_snapshot_reports_nothing(reader: Any) -> None:
    assert platform_metrics._state is not None
    stale = time.monotonic() - platform_metrics._state.max_age_s - 1
    platform_metrics._snapshot = _snapshot(taken_at=stale)
    assert _points(reader).get("dataq.runs.active", []) == []


@pytest.mark.parametrize(("state", "expected"), [("unreachable", [({}, 0)]), ("unknown", [])])
def test_broker_reachable_follows_the_probe(state: str, expected: list[Any]) -> None:
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader

    platform_metrics.reset()
    r = InMemoryMetricReader()
    platform_metrics.configure("test", gauges=True, broker_state=lambda: state, metric_readers=[r])
    try:
        assert _points(r).get("dataq.broker.reachable", []) == expected
    finally:
        platform_metrics.reset()


def test_the_snapshot_reads_unclaimed_queued_runs_and_the_heartbeat(db_session: Any) -> None:
    now = datetime.now(UTC)
    suite = _suite(db_session)
    for status, age, reason in [
        ("queued", 50, None),
        ("queued", 90, "starting"),  # held back by admission: not the oldest unclaimed
        ("running", 10, None),
        ("succeeded", 500, None),
    ]:
        db_session.add(
            Run(
                suite_id=suite.id,
                status=status,
                queued_reason=reason,
                created_at=now - timedelta(minutes=age),
            )
        )
    workspace_health_service.record_beat_heartbeat(db_session)
    db_session.commit()

    snap = platform_snapshot.take_snapshot(
        db_session, redis_url="redis://127.0.0.1:1/0", queue_names=("celery",), now=now
    )

    assert snap.runs_active == {"queued": 2, "running": 1}
    assert snap.oldest_queued_age_s == 50 * 60
    assert snap.beat_heartbeat_age_s is not None and snap.beat_heartbeat_age_s < 60
    assert snap.queue_depths is None, "an unreachable broker is unknown, not empty"


def test_a_failing_database_leaves_its_gauges_unknown() -> None:
    class _Down:
        def execute(self, *_a: Any, **_k: Any) -> Any:
            raise RuntimeError("connection refused")

        scalar = execute

        def rollback(self) -> None:
            pass

    snap = platform_snapshot.take_snapshot(
        _Down(),  # type: ignore[arg-type]
        redis_url="redis://127.0.0.1:1/0",
        queue_names=("celery",),
    )
    assert (snap.runs_active, snap.oldest_queued_age_s, snap.beat_heartbeat_age_s) == (
        None,
        None,
        None,
    )


def test_a_failed_refresh_reports_every_gauge_unknown_at_once(reader: Any) -> None:
    """The last good values must not stand in for three intervals after the source failed."""
    platform_metrics._snapshot = _snapshot()

    def _factory() -> Any:
        raise RuntimeError("pool exhausted")

    platform_snapshot.refresh_snapshot(_factory)
    points = _points(reader)
    assert not points.get("dataq.runs.active")
    assert not points.get("dataq.broker.queue.depth")
    assert not points.get("dataq.beat.heartbeat.age")


def test_a_refresh_that_outlasts_the_interval_is_reported_and_not_stacked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    import threading

    release = threading.Event()
    calls: list[int] = []
    warned: list[str] = []

    def _hung(_factory: Any) -> None:
        calls.append(1)
        release.wait(5)

    monkeypatch.setattr(platform_snapshot, "refresh_snapshot", _hung)
    monkeypatch.setattr(platform_metrics, "warn_failure", lambda kind, **_k: warned.append(kind))

    async def _run() -> None:
        stop = asyncio.Event()
        no_session: Any = lambda: None  # noqa: E731 - the hung refresh never opens one
        task = asyncio.create_task(platform_snapshot.snapshot_loop(no_session, stop, 0.05))
        await asyncio.sleep(0.3)
        stop.set()
        release.set()
        await asyncio.wait_for(task, 2)

    asyncio.run(_run())
    assert len(calls) == 1, "a hung refresh must keep its slot, not start a second"
    assert "snapshot_timeout" in warned


def test_a_failure_logs_at_once_then_at_most_once_per_interval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from structlog.testing import capture_logs

    clock = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    platform_metrics._warned.clear()
    with capture_logs() as logs:
        for _ in range(3):
            platform_metrics.warn_failure("runs", exc_info=False)
        clock[0] += platform_metrics._WARN_EVERY_S + 1
        platform_metrics.warn_failure("runs", exc_info=False)
        platform_metrics.failure_recovered("runs")
        platform_metrics.warn_failure("runs", exc_info=False)

    lines = [e for e in logs if e["event"] == "platform_metrics_failed"]
    assert [e["suppressed"] for e in lines] == [0, 2, 0]


def test_a_rejected_attribute_value_is_named_in_the_log(reader: Any) -> None:
    from structlog.testing import capture_logs

    platform_metrics._warned.clear()
    with capture_logs() as logs:
        platform_metrics.record_platform_failures("bogus_reason")
    (line,) = [e for e in logs if e["event"] == "platform_metrics_failed"]
    assert line["value"] == "bogus_reason"
    assert line["exc_info"] is False


def test_a_forked_child_never_exports_through_the_inherited_reader(
    tmp_path: Any,
) -> None:
    """The SDK restarts an inherited reader's thread in the child: without the owner check the
    child would send the parent's counts again, under the parent's instance id."""
    import warnings

    from opentelemetry.sdk.metrics.export import MetricExporter, MetricExportResult

    out = tmp_path / "exports"

    class _Recording(MetricExporter):  # type: ignore[misc]
        def export(self, metrics_data: Any, timeout_millis: float = 0, **_k: Any) -> Any:
            with out.open("a") as fh:
                fh.write(f"{os.getpid()}\n")
            return MetricExportResult.SUCCESS

        def force_flush(self, timeout_millis: float = 0) -> bool:
            return True

        def shutdown(self, timeout_millis: float = 0, **_k: Any) -> None:
            pass

    platform_metrics.reset()
    settings = Settings(platform_metrics_enabled=True, otel_exporter_otlp_endpoint="http://c:4318")
    try:
        assert platform_metrics.configure("test", settings, metric_exporters=[_Recording()])
        platform_metrics.record_platform_failures(PlatformFailure.STUCK)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)  # fork with threads
            pid = os.fork()
        if pid == 0:  # pragma: no cover - the child
            code = 1
            try:
                platform_metrics._state.meter_provider.force_flush()  # type: ignore[union-attr]
                code = 0
            finally:
                os._exit(code)  # never return into the parent's pytest
        _, status = os.waitpid(pid, 0)
        assert os.waitstatus_to_exitcode(status) == 0
        assert not out.exists(), "the child exported through the parent's reader"
        platform_metrics.flush()
        assert out.read_text().split() == [str(os.getpid())]
    finally:
        platform_metrics.reset()


# ─────────────────────────────── counting sites ───────────────────────────────


def test_a_dispatch_failure_counts_after_its_commit(
    db_session: Any, reader: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    suite = _suite(db_session)
    run = Run(suite_id=suite.id, status="queued")
    db_session.add(run)
    db_session.commit()

    def _down(_run_id: object) -> str:
        raise ConnectionError("broker down")

    monkeypatch.setattr(run_dispatch, "dispatch_run", _down)
    assert run_dispatch.dispatch_or_fail(db_session, run) is False
    assert _counter(reader, "dataq.runs.platform_failures") == {"dispatch_failed": 1}


def test_a_dispatch_whose_commit_fails_counts_nothing(
    db_session: Any, reader: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    suite = _suite(db_session)
    run = Run(suite_id=suite.id, status="queued")
    db_session.add(run)
    db_session.commit()

    def _down(_run_id: object) -> str:
        raise ConnectionError("broker down")

    def _no_commit() -> None:
        raise RuntimeError("database gone")

    monkeypatch.setattr(run_dispatch, "dispatch_run", _down)
    monkeypatch.setattr(db_session, "commit", _no_commit)
    with pytest.raises(RuntimeError):
        run_dispatch.dispatch_or_fail(db_session, run)
    assert _counter(reader, "dataq.runs.platform_failures") == {}


def test_the_reaper_counts_each_reason(db_session: Any, reader: Any) -> None:
    _run(db_session, status="queued", created_min_ago=90)  # never picked up
    _run(db_session, status="running", created_min_ago=95, started_min_ago=90)  # stuck
    held = _run(db_session, status="queued", created_min_ago=90)
    held.queued_reason = "starting"  # held back by admission: reaped as stuck
    db_session.commit()

    reaped = run_service.reap_stuck_runs(
        db_session, threshold_minutes=60, now=REAPER_NOW, broker_idle=lambda: False
    )

    assert len(reaped) == 3
    assert _counter(reader, "dataq.runs.platform_failures") == {
        "never_picked_up": 1,
        "stuck": 2,
    }


def test_the_reaper_counts_a_lost_queued_run(db_session: Any, reader: Any) -> None:
    lost = _run(db_session, status="queued", created_min_ago=40)

    run_service.reap_stuck_runs(
        db_session,
        threshold_minutes=60,
        queued_threshold_minutes=30,
        broker_idle=lambda: True,
        now=REAPER_NOW,
    )

    db_session.refresh(lost)
    assert lost.failure_reason == run_dispatch.LOST_QUEUED_REASON
    assert _counter(reader, "dataq.runs.platform_failures") == {"lost_queued": 1}


def test_a_lost_worker_counts_once(db_session: Any, reader: Any) -> None:
    run = _run(db_session, status="running", created_min_ago=5, started_min_ago=4)
    assert run_service.fail_run_worker_lost(db_session, run_id=run.id) is True
    assert run_service.fail_run_worker_lost(db_session, run_id=run.id) is False
    assert _counter(reader, "dataq.runs.platform_failures") == {"worker_lost": 1}


def test_the_schedule_tick_counts_the_runs_it_failed(
    db_session: Any, reader: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _schedules(db_session, _schedule_suite(db_session), 3)

    def _down(_run_id: object) -> str:
        raise ConnectionError("broker down")

    monkeypatch.setattr(run_dispatch, "dispatch_run", _down)
    summary = schedule_dispatch.dispatch_due_schedules(db_session, now=SCHEDULE_NOW)

    assert summary["dispatch_failed"] == 3
    assert _counter(reader, "dataq.runs.platform_failures") == {"dispatch_failed": 3}


def test_the_schedule_tick_counts_its_attempts_when_the_driver_hides_the_rowcount(
    db_session: Any, reader: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _schedules(db_session, _schedule_suite(db_session), 2)

    def _down(_run_id: object) -> str:
        raise ConnectionError("broker down")

    class _NoRowcount:
        def __init__(self, inner: Any) -> None:
            self._inner = inner
            self.rowcount = -1

    real_execute = db_session.execute

    def _execute(stmt: Any, *a: Any, **k: Any) -> Any:
        result = real_execute(stmt, *a, **k)
        return _NoRowcount(result) if getattr(stmt, "is_update", False) else result

    monkeypatch.setattr(run_dispatch, "dispatch_run", _down)
    monkeypatch.setattr(db_session, "execute", _execute)
    schedule_dispatch.dispatch_due_schedules(db_session, now=SCHEDULE_NOW)

    assert _counter(reader, "dataq.runs.platform_failures") == {"dispatch_failed": 2}


def test_failed_deliveries_count_by_channel_type(db_session: Any, reader: Any) -> None:
    suite = _suite(db_session)
    outcomes = [
        failed(Destination("slack"), DeliveryReason.UNREACHABLE),
        failed(Destination("teams"), DeliveryReason.UNREACHABLE),
        delivered(Destination("email")),
    ]
    delivery_service.record_outcomes(db_session, suite_id=suite.id, run_id=None, outcomes=outcomes)
    assert _counter(reader, "dataq.alerts.delivery_failures") == {"slack": 1, "teams": 1}
