"""Pipeline duration + overdue baselines (#1653)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select

from backend.app.alerting.base import AlertUndeliverableError, PipelineBaselineReport
from backend.app.db.models import (
    Connection,
    PipelineRun,
    Suite,
    TriggerBinding,
    User,
    WorkspaceHealth,
)
from backend.app.services import pipeline_baseline as pb

NOW = datetime(2026, 9, 29, 12, 0, tzinfo=UTC)


class _Publisher:
    def __init__(self, undeliverable: bool = False) -> None:
        self.reports: list[PipelineBaselineReport] = []
        self.undeliverable = undeliverable

    def publish_workspace_signal(self, session: Any, report: PipelineBaselineReport) -> bool:
        if self.undeliverable:
            raise AlertUndeliverableError("no alert channel is configured")
        self.reports.append(report)
        return True


@pytest.fixture
def publisher(monkeypatch: pytest.MonkeyPatch) -> _Publisher:
    pub = _Publisher()
    monkeypatch.setattr(pb, "get_health_publisher", lambda: pub)
    return pub


@pytest.fixture
def world(db_session: Any) -> dict[str, Any]:
    owner = User(aad_object_id=uuid.uuid4().hex, email=f"{uuid.uuid4().hex[:8]}@x.io")
    db_session.add(owner)
    db_session.flush()
    airflow = Connection(
        name=f"af-{uuid.uuid4().hex[:6]}",
        type="airflow",
        env="dev",
        config={"base_url": "https://airflow.example.com"},
        secret_ref="kv-af",
        created_by=owner.id,
        last_polled_at=NOW,
    )
    warehouse = Connection(
        name=f"pg-{uuid.uuid4().hex[:6]}",
        type="postgres",
        env="dev",
        config={"host": "h", "database": "d", "user": "u"},
        secret_ref="kv-pg",
        created_by=owner.id,
    )
    db_session.add_all([airflow, warehouse])
    db_session.flush()
    suite = Suite(name="bound", connection_id=warehouse.id, created_by=owner.id)
    db_session.add(suite)
    db_session.flush()
    db_session.add(
        TriggerBinding(
            provider="airflow", pipeline_or_dag_id="load_orders", env="dev", suite_id=suite.id
        )
    )
    db_session.commit()
    return {"conn": airflow}


def _run(
    db_session: Any,
    world: dict[str, Any],
    *,
    started: datetime,
    seconds: float,
    env: str = "dev",
    status: str = "succeeded",
) -> PipelineRun:
    run = PipelineRun(
        provider="airflow",
        connection_id=world["conn"].id,
        provider_run_id=uuid.uuid4().hex,
        pipeline_or_dag_id="load_orders",
        env=env,
        status=status,
        started_at=started,
        finished_at=started + timedelta(seconds=seconds),
    )
    db_session.add(run)
    db_session.commit()
    return run


def _daily(
    db_session: Any, world: dict[str, Any], durations: list[float], *, last: datetime
) -> list[PipelineRun]:
    n = len(durations)
    return [
        _run(db_session, world, started=last - timedelta(days=n - 1 - i), seconds=d)
        for i, d in enumerate(durations)
    ]


def test_too_little_history_reports_the_mean_but_no_score(
    db_session: Any, world: dict[str, Any]
) -> None:
    runs = _daily(db_session, world, [100, 110, 90, 500], last=NOW)
    score = pb.score_duration(db_session, runs[-1])
    assert score is not None
    assert score.points == 3 and score.insufficient_history
    assert score.mean_seconds == 100 and score.z_score is None
    assert score.delay_seconds == 400


def test_a_slow_run_scores_far_out_and_a_normal_one_does_not(
    db_session: Any, world: dict[str, Any]
) -> None:
    runs = _daily(db_session, world, [100, 104, 96, 102, 98, 100, 101, 400], last=NOW)
    slow = pb.score_duration(db_session, runs[-1])
    normal = pb.score_duration(db_session, runs[-2])
    assert slow is not None and slow.z_score is not None and slow.z_score > 10
    assert normal is not None and normal.z_score is not None and normal.z_score < 1


def test_a_clockwork_pipeline_is_not_flagged_for_a_tiny_wobble(
    db_session: Any, world: dict[str, Any]
) -> None:
    """Zero variance would make any change infinitely unusual; the floor is 10% of the mean."""
    runs = _daily(db_session, world, [60, 60, 60, 60, 60, 60, 61], last=NOW)
    score = pb.score_duration(db_session, runs[-1])
    assert score is not None and score.z_score is not None and score.z_score < 1


def test_a_clockwork_pipeline_is_still_flagged_for_a_real_jump(
    db_session: Any, world: dict[str, Any]
) -> None:
    runs = _daily(db_session, world, [60, 60, 60, 60, 60, 60, 600], last=NOW)
    score = pb.score_duration(db_session, runs[-1])
    assert score is not None and score.z_score is not None and score.z_score > 50


def test_other_envs_and_later_runs_are_not_history(db_session: Any, world: dict[str, Any]) -> None:
    runs = _daily(db_session, world, [100, 100, 100, 100, 100, 100], last=NOW)
    for i in range(6):
        _run(db_session, world, started=NOW - timedelta(days=i, hours=1), seconds=9000, env="prod")
    _run(db_session, world, started=NOW + timedelta(days=1), seconds=9000)
    score = pb.score_duration(db_session, runs[-1])
    assert score is not None and score.points == 5 and score.mean_seconds == 100


def test_overdue_uses_the_cadence_threshold(db_session: Any, world: dict[str, Any]) -> None:
    _daily(db_session, world, [100] * 6, last=NOW - timedelta(days=3))
    overdue = pb.evaluate_overdue(
        db_session, provider="airflow", pipeline_or_dag_id="load_orders", env="dev", now=NOW
    )
    # Daily runs: largest gap 24 h, threshold 30 h; the last run was 72 h ago.
    assert overdue is not None and overdue.threshold_hours == 30.0
    assert overdue.hours_since_last_success == pytest.approx(72.0, abs=0.01)
    assert (
        pb.evaluate_overdue(
            db_session,
            provider="airflow",
            pipeline_or_dag_id="load_orders",
            env="dev",
            now=NOW - timedelta(days=2),
        )
        is None
    )


def _polled(db_session: Any, world: dict[str, Any], at: datetime, failures: int = 0) -> None:
    world["conn"].last_polled_at = at
    world["conn"].consecutive_poll_failures = failures
    db_session.commit()


def _flag(db_session: Any) -> WorkspaceHealth | None:
    flag: WorkspaceHealth | None = db_session.scalar(
        select(WorkspaceHealth).where(
            WorkspaceHealth.key == pb.signal_key("airflow", "load_orders", "dev")
        )
    )
    return flag


def test_a_slow_run_alerts_once_then_recovers(
    db_session: Any, world: dict[str, Any], publisher: _Publisher
) -> None:
    _daily(db_session, world, [100, 104, 96, 102, 98, 100, 101, 400], last=NOW - timedelta(hours=1))

    assert pb.run_pipeline_baseline_check(db_session, now=NOW)["alerted"] == 1
    assert pb.run_pipeline_baseline_check(db_session, now=NOW)["ok"] == 1  # no re-alert
    [report] = publisher.reports
    assert report.is_failing and report.duration_seconds == 400 and not report.is_overdue
    flag = _flag(db_session)
    assert flag is not None and flag.alerted_at == NOW
    assert flag.payload is not None and flag.payload["reason"] == "duration"

    _run(db_session, world, started=NOW + timedelta(minutes=5), seconds=100)
    later = NOW + timedelta(hours=1)
    _polled(db_session, world, later)
    assert pb.run_pipeline_baseline_check(db_session, now=later)["recovered"] == 1
    assert not publisher.reports[-1].is_failing
    flag = _flag(db_session)
    assert flag is not None and flag.alerted_at is None


def test_an_overdue_pipeline_alerts(
    db_session: Any, world: dict[str, Any], publisher: _Publisher
) -> None:
    _daily(db_session, world, [100] * 6, last=NOW - timedelta(days=3))
    assert pb.run_pipeline_baseline_check(db_session, now=NOW)["alerted"] == 1
    assert publisher.reports[0].is_overdue


def test_undeliverable_is_retried_not_recorded(
    db_session: Any, world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pb, "get_health_publisher", lambda: _Publisher(undeliverable=True))
    _daily(db_session, world, [100] * 6, last=NOW - timedelta(days=3))
    assert pb.run_pipeline_baseline_check(db_session, now=NOW)["undeliverable"] == 1
    flag = _flag(db_session)
    assert flag is None or flag.alerted_at is None


def test_an_unbound_pipeline_is_not_watched(
    db_session: Any, world: dict[str, Any], publisher: _Publisher
) -> None:
    for binding in db_session.scalars(select(TriggerBinding)):
        binding.enabled = False
    db_session.commit()
    _daily(db_session, world, [100] * 6, last=NOW - timedelta(days=3))
    counts = pb.run_pipeline_baseline_check(db_session, now=NOW)
    assert counts["alerted"] == 0 and counts["ok"] == 0
    assert publisher.reports == []


def test_zero_threshold_disables_the_check(
    db_session: Any, world: dict[str, Any], publisher: _Publisher, monkeypatch: pytest.MonkeyPatch
) -> None:
    from backend.app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "pipeline_baseline_z_threshold", 0.0)
    _daily(db_session, world, [100] * 6, last=NOW - timedelta(days=3))
    assert pb.run_pipeline_baseline_check(db_session, now=NOW)["alerted"] == 0
    assert publisher.reports == []


@pytest.mark.parametrize(
    "failures, polled_ago", [(3, timedelta(minutes=5)), (0, timedelta(hours=2))]
)
def test_a_polling_outage_is_not_reported_as_an_overdue_pipeline(
    db_session: Any,
    world: dict[str, Any],
    publisher: _Publisher,
    failures: int,
    polled_ago: timedelta,
) -> None:
    """No new rows while DataQ can't poll proves nothing; the poll-health alerts own that."""
    _daily(db_session, world, [100] * 6, last=NOW - timedelta(days=3))
    _polled(db_session, world, NOW - polled_ago, failures=failures)
    counts = pb.run_pipeline_baseline_check(db_session, now=NOW)
    assert counts["unknown"] == 1 and counts["alerted"] == 0
    assert publisher.reports == []


def test_an_outstanding_alert_is_cleared_quietly_once_the_pipeline_is_unwatched(
    db_session: Any, world: dict[str, Any], publisher: _Publisher
) -> None:
    _daily(db_session, world, [100] * 6, last=NOW - timedelta(days=3))
    assert pb.run_pipeline_baseline_check(db_session, now=NOW)["alerted"] == 1
    for binding in db_session.scalars(select(TriggerBinding)):
        binding.enabled = False
    db_session.commit()

    assert pb.run_pipeline_baseline_check(db_session, now=NOW)["cleared"] == 1
    flag = _flag(db_session)
    assert flag is not None and flag.alerted_at is None
    assert flag.payload is not None and flag.payload["reason"] == "unwatched"
    assert len(publisher.reports) == 1  # no "back to normal" was claimed


# ── a failed run (#3097) ────────────────────────────────────────────────────────


def test_a_failed_run_alerts_once_then_a_success_recovers_it(
    db_session: Any, world: dict[str, Any], publisher: _Publisher
) -> None:
    """No history is needed: one failed run of a bound pipeline is the alert."""
    failed = _run(db_session, world, started=NOW - timedelta(hours=1), seconds=60, status="failed")

    assert pb.run_pipeline_baseline_check(db_session, now=NOW)["alerted"] == 1
    [report] = publisher.reports
    assert report.is_failing and report.is_failed_run
    assert report.failed_run_id == failed.provider_run_id
    assert report.failed_at == failed.finished_at
    flag = _flag(db_session)
    assert flag is not None and flag.payload is not None
    assert flag.payload["reason"] == "failed_run"

    # The same failure seen again (a replayed event, the next tick) says nothing new.
    assert pb.run_pipeline_baseline_check(db_session, now=NOW)["ok"] == 1
    # A second failure before any success is still one outage.
    _run(db_session, world, started=NOW - timedelta(minutes=30), seconds=60, status="failed")
    assert pb.run_pipeline_baseline_check(db_session, now=NOW)["ok"] == 1
    assert len(publisher.reports) == 1

    _run(db_session, world, started=NOW + timedelta(minutes=5), seconds=60)
    later = NOW + timedelta(hours=1)
    _polled(db_session, world, later)
    assert pb.run_pipeline_baseline_check(db_session, now=later)["recovered"] == 1
    assert not publisher.reports[-1].is_failing


def test_a_run_still_going_after_a_failure_does_not_recover_it(
    db_session: Any, world: dict[str, Any], publisher: _Publisher
) -> None:
    _run(db_session, world, started=NOW - timedelta(hours=1), seconds=60, status="failed")
    _run(db_session, world, started=NOW - timedelta(minutes=5), seconds=60, status="running")
    assert pb.run_pipeline_baseline_check(db_session, now=NOW)["alerted"] == 1
    assert publisher.reports[0].is_failed_run


def test_a_failure_after_a_success_alerts_and_an_earlier_one_does_not(
    db_session: Any, world: dict[str, Any], publisher: _Publisher
) -> None:
    _run(db_session, world, started=NOW - timedelta(hours=3), seconds=60, status="failed")
    _run(db_session, world, started=NOW - timedelta(hours=2), seconds=60)
    assert pb.run_pipeline_baseline_check(db_session, now=NOW)["alerted"] == 0
    _run(db_session, world, started=NOW - timedelta(hours=1), seconds=60, status="failed")
    assert pb.run_pipeline_baseline_check(db_session, now=NOW)["alerted"] == 1


def test_a_cancelled_run_is_not_a_failure(
    db_session: Any, world: dict[str, Any], publisher: _Publisher
) -> None:
    _run(db_session, world, started=NOW - timedelta(hours=1), seconds=60, status="cancelled")
    assert pb.run_pipeline_baseline_check(db_session, now=NOW)["alerted"] == 0
    assert publisher.reports == []


def test_a_cancelled_retry_does_not_recover_a_failure(
    db_session: Any, world: dict[str, Any], publisher: _Publisher
) -> None:
    """Nothing succeeded, so nothing is back to normal."""
    _run(db_session, world, started=NOW - timedelta(hours=2), seconds=60, status="failed")
    assert pb.run_pipeline_baseline_check(db_session, now=NOW)["alerted"] == 1
    _run(db_session, world, started=NOW - timedelta(hours=1), seconds=60, status="cancelled")
    counts = pb.run_pipeline_baseline_check(db_session, now=NOW)
    assert counts["recovered"] == 0 and counts["ok"] == 1
    assert len(publisher.reports) == 1


def test_an_old_failure_is_not_news_and_never_reads_as_recovered(
    db_session: Any, world: dict[str, Any], publisher: _Publisher
) -> None:
    """The first tick after an upgrade must not page for a pipeline that failed months ago."""
    _run(db_session, world, started=NOW - timedelta(days=90), seconds=60, status="failed")
    assert pb.run_pipeline_baseline_check(db_session, now=NOW)["alerted"] == 0
    assert publisher.reports == []

    # A failure alerted, then left without a new run past the window, stays outstanding.
    _run(db_session, world, started=NOW - timedelta(hours=1), seconds=60, status="failed")
    assert pb.run_pipeline_baseline_check(db_session, now=NOW)["alerted"] == 1
    later = NOW + pb.FAILURE_FRESH + timedelta(hours=1)
    _polled(db_session, world, later)
    counts = pb.run_pipeline_baseline_check(db_session, now=later)
    assert counts["recovered"] == 0
    flag = _flag(db_session)
    assert flag is not None and flag.alerted_at is not None


def test_an_unbound_pipelines_failure_does_not_alert(
    db_session: Any, world: dict[str, Any], publisher: _Publisher
) -> None:
    for binding in db_session.scalars(select(TriggerBinding)):
        binding.enabled = False
    db_session.commit()
    _run(db_session, world, started=NOW - timedelta(hours=1), seconds=60, status="failed")
    assert pb.run_pipeline_baseline_check(db_session, now=NOW)["alerted"] == 0
    assert publisher.reports == []


def test_zero_threshold_still_alerts_a_failed_run(
    db_session: Any, world: dict[str, Any], publisher: _Publisher, monkeypatch: pytest.MonkeyPatch
) -> None:
    """0 turns off the duration and overdue signals, not the failure alert."""
    from backend.app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "pipeline_baseline_z_threshold", 0.0)
    _run(db_session, world, started=NOW - timedelta(hours=1), seconds=60, status="failed")
    assert pb.run_pipeline_baseline_check(db_session, now=NOW)["alerted"] == 1
    assert publisher.reports[0].is_failed_run


def test_a_failure_on_top_of_an_overdue_alert_is_sent_once(
    db_session: Any, world: dict[str, Any], publisher: _Publisher
) -> None:
    _daily(db_session, world, [100] * 6, last=NOW - timedelta(days=3))
    assert pb.run_pipeline_baseline_check(db_session, now=NOW)["alerted"] == 1
    assert publisher.reports[0].is_overdue

    _run(db_session, world, started=NOW - timedelta(minutes=10), seconds=60, status="failed")
    assert pb.run_pipeline_baseline_check(db_session, now=NOW)["alerted"] == 1
    assert publisher.reports[-1].is_failed_run
    assert pb.run_pipeline_baseline_check(db_session, now=NOW)["ok"] == 1
    assert len(publisher.reports) == 2


def test_a_failure_after_a_slow_success_is_a_new_outage(
    db_session: Any, world: dict[str, Any], publisher: _Publisher
) -> None:
    _daily(db_session, world, [100] * 6, last=NOW - timedelta(days=1))
    _run(db_session, world, started=NOW - timedelta(hours=3), seconds=60, status="failed")
    assert pb.run_pipeline_baseline_check(db_session, now=NOW)["alerted"] == 1

    _run(db_session, world, started=NOW - timedelta(hours=2), seconds=5000)  # slow success
    assert pb.run_pipeline_baseline_check(db_session, now=NOW)["ok"] == 1
    flag = _flag(db_session)
    assert flag is not None and flag.payload is not None
    assert flag.payload["reason"] == "duration"

    _run(db_session, world, started=NOW - timedelta(minutes=30), seconds=60, status="failed")
    assert pb.run_pipeline_baseline_check(db_session, now=NOW)["alerted"] == 1
    assert publisher.reports[-1].is_failed_run
    assert len(publisher.reports) == 2


def test_turning_the_threshold_to_zero_closes_an_overdue_alert_quietly(
    db_session: Any, world: dict[str, Any], publisher: _Publisher, monkeypatch: pytest.MonkeyPatch
) -> None:
    from backend.app.core.config import get_settings

    _daily(db_session, world, [100] * 6, last=NOW - timedelta(days=3))
    assert pb.run_pipeline_baseline_check(db_session, now=NOW)["alerted"] == 1

    monkeypatch.setattr(get_settings(), "pipeline_baseline_z_threshold", 0.0)
    counts = pb.run_pipeline_baseline_check(db_session, now=NOW)
    assert counts["cleared"] == 1 and counts["recovered"] == 0
    assert len(publisher.reports) == 1  # no "back to normal" was claimed
    flag = _flag(db_session)
    assert flag is not None and flag.alerted_at is None
    assert flag.payload is not None and flag.payload["reason"] == "disabled"


def test_a_failed_run_alert_is_retried_while_undeliverable(
    db_session: Any, world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pb, "get_health_publisher", lambda: _Publisher(undeliverable=True))
    _run(db_session, world, started=NOW - timedelta(hours=1), seconds=60, status="failed")
    assert pb.run_pipeline_baseline_check(db_session, now=NOW)["undeliverable"] == 1
    flag = _flag(db_session)
    assert flag is None or flag.alerted_at is None


def test_the_failed_run_alert_names_the_run_but_never_the_providers_text() -> None:
    from backend.app.alerting import render
    from backend.app.alerting.base import HEALTH_FAILING

    report = PipelineBaselineReport(
        state=HEALTH_FAILING,
        provider="airflow",
        pipeline_or_dag_id="load_orders",
        env="dev",
        failed_run_id="manual__2026-09-29T11:00:00",
        failed_at=NOW,
    )
    assert (
        render.pipeline_headline(report)
        == "DataQ — pipeline run failed: Apache Airflow load_orders (dev)"
    )
    facts = dict(render.pipeline_facts(report))
    assert facts["Failed run"] == "manual__2026-09-29T11:00:00"
    assert facts["Failed at"].startswith("2026-09-29 12:00")
    assert "Results → Pipeline runs" in render.pipeline_impact(report)
    assert not hasattr(report, "failure_reason")
