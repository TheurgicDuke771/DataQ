"""The test-results import's worker wiring (ADR 0057 §1, §2): dispatch on a finished run, the
read-and-record step, the pending retry and the 24-hour give-up."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from backend.app.db.models import Connection, PipelineRun, Run
from backend.app.orchestration.base import ExternalTestsUnavailable, RunUpdate
from backend.app.orchestration.dbt import DbtConfig, DbtProvider
from backend.app.services import orchestration_service
from backend.app.services import test_results_import as importer
from backend.app.worker import tasks
from backend.app.worker.celery_app import celery_app
from backend.tests.services import test_test_results_import as _base
from backend.tests.services.test_test_results_import import _FIXTURES, _INVOCATION, _JOB, _World
from backend.tests.support.fake_secret_store import FakeSecretStore

world = _base.world
hooks = _base.hooks

NOW = datetime(2026, 12, 13, 9, 0, tzinfo=UTC)


def _secrets(*, raises: bool = False) -> FakeSecretStore:
    if raises:
        return FakeSecretStore(
            raise_on_get=RuntimeError("vault at https://kv.example/secret?sig=s3cr3t is down")
        )
    return FakeSecretStore(default="unused-for-file")


class _Spy:
    def __init__(self) -> None:
        self.calls: list[tuple[str, list[Any]]] = []

    def __call__(self, name: str, *, args: list[Any] | None = None, **_: Any) -> None:
        self.calls.append((name, args or []))


@pytest.fixture
def spy(monkeypatch: pytest.MonkeyPatch) -> _Spy:
    spy = _Spy()
    monkeypatch.setattr(celery_app, "send_task", spy)
    return spy


def _store(tmp_path: Path, *, artefacts: bool = True, manifest: bytes | None = None) -> str:
    latest = tmp_path / _JOB / "latest"
    latest.mkdir(parents=True, exist_ok=True)
    if artefacts:
        (latest / "run_results.json").write_bytes(
            (_FIXTURES / "dbt_run_results_v6_outcomes.json").read_bytes()
        )
        (latest / "manifest.json").write_bytes(
            manifest or (_FIXTURES / "dbt_manifest_v12_postgres.json").read_bytes()
        )
    return f"file://{tmp_path}"


def _opt_in(world: _World, tmp_path: Path, **store: Any) -> None:
    world.dbt.config = {
        **world.dbt.config,
        "artifacts_uri": _store(tmp_path, **store),
        "import_test_results": True,
    }
    world.db.commit()


def _pipeline_run(
    world: _World,
    *,
    run_id: str = _INVOCATION,
    status: str = "failed",
    finished_at: datetime | None = None,
) -> PipelineRun:
    run = PipelineRun(
        provider="dbt",
        connection_id=world.dbt.id,
        provider_run_id=run_id,
        pipeline_or_dag_id=_JOB,
        env="dev",
        status=status,
        finished_at=finished_at,
    )
    world.db.add(run)
    world.db.commit()
    return run


def _import(world: _World, run: PipelineRun, *, now: datetime = NOW, **secrets: Any) -> str:
    outcome = importer.import_pipeline_run(
        world.db, pipeline_run_id=run.id, secret_store=_secrets(**secrets), now=now
    )
    world.db.expire_all()
    return outcome


# ── the setting ───────────────────────────────────────────────────────────────


def test_the_import_is_off_by_default() -> None:
    config = DbtConfig.model_validate(
        {"project_name": "p", "artifacts_uri": "file:///d", "jobs": ["j"]}
    )
    assert config.import_test_results is False
    on = DbtConfig.model_validate(
        {
            "project_name": "p",
            "artifacts_uri": "file:///d",
            "jobs": ["j"],
            "import_test_results": True,
        }
    )
    assert on.import_test_results is True


def test_the_setting_must_be_a_real_boolean() -> None:
    # The stored config is read by key, so a coerced "true" would save and still read as off.
    with pytest.raises(ValidationError):
        DbtConfig.model_validate(
            {
                "project_name": "p",
                "artifacts_uri": "file:///d",
                "jobs": ["j"],
                "import_test_results": "true",
            }
        )


def test_an_unregistered_provider_type_reads_as_off() -> None:
    connection = Connection(type="not-a-provider", config={"import_test_results": True})
    assert importer.import_reader(connection) is None


# ── dispatch ──────────────────────────────────────────────────────────────────


def _update(status: str) -> RunUpdate:
    return RunUpdate(
        provider_run_id=f"inv-{uuid.uuid4().hex[:6]}",
        pipeline_or_dag_id=_JOB,
        resource_name="shop",
        status=status,
    )


@pytest.mark.parametrize("status", ["succeeded", "failed"])
def test_a_finished_run_queues_its_import_when_opted_in(
    world: _World, tmp_path: Path, spy: _Spy, status: str
) -> None:
    _opt_in(world, tmp_path)
    result = orchestration_service.ingest_event(
        world.db, provider_impl=DbtProvider(), update=_update(status), secret_store=_secrets()
    )
    assert result.pipeline_run is not None
    assert ("import_test_results", [str(result.pipeline_run.id)]) in spy.calls


def test_a_running_run_queues_nothing(world: _World, tmp_path: Path, spy: _Spy) -> None:
    _opt_in(world, tmp_path)
    orchestration_service.ingest_event(
        world.db, provider_impl=DbtProvider(), update=_update("running"), secret_store=_secrets()
    )
    assert not [c for c in spy.calls if c[0] == "import_test_results"]


def test_a_connection_that_did_not_opt_in_queues_nothing(world: _World, spy: _Spy) -> None:
    orchestration_service.ingest_event(
        world.db, provider_impl=DbtProvider(), update=_update("succeeded"), secret_store=_secrets()
    )
    assert not [c for c in spy.calls if c[0] == "import_test_results"]


def test_a_provider_without_the_capability_queues_nothing(
    world: _World, tmp_path: Path, spy: _Spy, monkeypatch: pytest.MonkeyPatch
) -> None:
    _opt_in(world, tmp_path)
    monkeypatch.delattr(DbtProvider, "read_test_results")
    orchestration_service.ingest_event(
        world.db, provider_impl=DbtProvider(), update=_update("succeeded"), secret_store=_secrets()
    )
    assert not [c for c in spy.calls if c[0] == "import_test_results"]


def test_the_poll_path_queues_each_finished_run(world: _World, tmp_path: Path, spy: _Spy) -> None:
    _opt_in(world, tmp_path)
    result = orchestration_service.ingest_polled_runs(
        world.db,
        provider_impl=DbtProvider(),
        connection=world.dbt,
        updates=[_update("succeeded"), _update("failed"), _update("running")],
        skip_updated_since=NOW,
    )
    queued = [args for name, args in spy.calls if name == "import_test_results"]
    finished = [str(r.id) for r in result.pipeline_runs if r.status != "running"]
    assert sorted(a[0] for a in queued) == sorted(finished)


def test_a_broker_failure_does_not_fail_ingestion(
    world: _World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _opt_in(world, tmp_path)

    def down(name: str, **_: Any) -> None:
        raise ConnectionError("broker down")

    monkeypatch.setattr(celery_app, "send_task", down)
    result = orchestration_service.ingest_event(
        world.db, provider_impl=DbtProvider(), update=_update("failed"), secret_store=_secrets()
    )
    assert result.pipeline_run is not None
    # Marked before queueing, so the sweep recovers the task the broker lost.
    world.db.expire_all()
    stored = world.db.get(PipelineRun, result.pipeline_run.id)
    assert stored is not None and stored.test_results_pending_since is not None
    assert stored.test_results_import == {"status": "queued"}
    assert importer.retry_pending(world.db, secret_store=_secrets(), now=datetime.now(UTC)) == {
        "pending": 1
    }


# ── read and record ───────────────────────────────────────────────────────────


def test_a_run_whose_artefacts_match_is_imported(world: _World, tmp_path: Path, hooks: Any) -> None:
    _opt_in(world, tmp_path)
    run = _pipeline_run(world)
    assert _import(world, run) == "imported"
    stored = world.db.get(PipelineRun, run.id)
    assert stored is not None and stored.test_results_pending_since is None
    state = stored.test_results_import or {}
    assert (state["status"], state["imported"]) == ("imported", 10)
    assert world.db.scalars(select(Run).where(Run.triggered_by.like("import:%"))).all()


def test_a_run_queued_again_keeps_its_first_report(
    world: _World, tmp_path: Path, hooks: Any, spy: _Spy
) -> None:
    _opt_in(world, tmp_path)
    run = _pipeline_run(world)
    assert _import(world, run) == "imported"
    first = world.db.get(PipelineRun, run.id)
    assert first is not None
    report = dict(first.test_results_import or {})
    assert _import(world, run, now=NOW + timedelta(minutes=10)) == "imported"
    again = world.db.get(PipelineRun, run.id)
    assert again is not None and again.test_results_import == report

    orchestration_service.ingest_event(
        world.db,
        provider_impl=DbtProvider(),
        update=RunUpdate(
            provider_run_id=_INVOCATION,
            pipeline_or_dag_id=_JOB,
            resource_name="shop",
            status="failed",
        ),
        secret_store=_secrets(),
    )
    assert not [c for c in spy.calls if c[0] == "import_test_results"]


def test_missing_artefacts_stay_pending_then_give_up_after_a_day(
    world: _World, tmp_path: Path
) -> None:
    _opt_in(world, tmp_path, artefacts=False)
    run = _pipeline_run(world)

    assert _import(world, run) == "pending"
    stored = world.db.get(PipelineRun, run.id)
    assert stored is not None and stored.test_results_pending_since == NOW
    assert (stored.test_results_import or {})["reason"] == "missing"

    assert _import(world, run, now=NOW + timedelta(hours=6)) == "pending"
    stored = world.db.get(PipelineRun, run.id)
    assert stored is not None and stored.test_results_pending_since == NOW  # the first miss

    assert _import(world, run, now=NOW + importer.PENDING_WINDOW) == "unavailable"
    stored = world.db.get(PipelineRun, run.id)
    assert stored is not None and stored.test_results_pending_since is None
    state = stored.test_results_import or {}
    assert (state["status"], state["reason"], state["last_reason"]) == (
        "unavailable",
        "timed_out",
        "missing",
    )


def test_artefacts_that_arrive_late_are_imported(world: _World, tmp_path: Path, hooks: Any) -> None:
    _opt_in(world, tmp_path, artefacts=False)
    run = _pipeline_run(world)
    assert _import(world, run) == "pending"
    _store(tmp_path)
    assert _import(world, run, now=NOW + timedelta(minutes=10)) == "imported"


def test_another_invocations_artefacts_are_pending_as_stale(world: _World, tmp_path: Path) -> None:
    _opt_in(world, tmp_path)
    run = _pipeline_run(world, run_id="a-later-invocation")
    assert _import(world, run) == "pending"
    stored = world.db.get(PipelineRun, run.id)
    assert stored is not None and (stored.test_results_import or {})["reason"] == "stale"


# The outcomes fixture's run_results.json was generated at 2026-12-12T07:30:49.97Z.
_FIXTURE_WRITTEN = datetime(2026, 12, 12, 7, 30, 49, tzinfo=UTC)
_EARLIER = "an-earlier-invocation"


def _rewrite_invocation(tmp_path: Path, name: str, invocation_id: str) -> None:
    path = tmp_path / _JOB / "latest" / name
    doc = json.loads(path.read_bytes())
    doc["metadata"]["invocation_id"] = invocation_id
    path.write_bytes(json.dumps(doc).encode())


def test_a_newer_builds_artefacts_end_the_import_after_the_grace(
    world: _World, tmp_path: Path
) -> None:
    _opt_in(world, tmp_path)
    run = _pipeline_run(world, run_id=_EARLIER, finished_at=_FIXTURE_WRITTEN - timedelta(hours=1))
    assert _import(world, run) == "pending"
    almost = NOW + importer.SUPERSEDED_GRACE - timedelta(minutes=1)
    assert _import(world, run, now=almost) == "pending"
    assert _import(world, run, now=NOW + importer.SUPERSEDED_GRACE) == "unavailable"
    stored = world.db.get(PipelineRun, run.id)
    assert stored is not None and stored.test_results_pending_since is None
    state = stored.test_results_import or {}
    assert (state["status"], state["reason"], state["last_reason"]) == (
        "unavailable",
        "superseded",
        "stale",
    )


def test_an_overlapping_runs_late_upload_inside_the_grace_is_imported(
    world: _World, tmp_path: Path, hooks: Any
) -> None:
    _opt_in(world, tmp_path)
    run = _pipeline_run(world, run_id=_EARLIER, finished_at=_FIXTURE_WRITTEN - timedelta(hours=1))
    assert _import(world, run) == "pending"  # a newer build's artefacts uploaded first
    for name in ("run_results.json", "manifest.json"):
        _rewrite_invocation(tmp_path, name, _EARLIER)  # then the run's own land
    assert _import(world, run, now=NOW + timedelta(minutes=30)) == "imported"


def test_a_manifest_from_another_invocation_is_never_superseded(
    world: _World, tmp_path: Path
) -> None:
    _opt_in(world, tmp_path)
    _rewrite_invocation(tmp_path, "manifest.json", "a-dbt-ls-afterwards")
    run = _pipeline_run(world, finished_at=_FIXTURE_WRITTEN - timedelta(hours=1))
    assert _import(world, run) == "pending"
    assert _import(world, run, now=NOW + importer.SUPERSEDED_GRACE * 2) == "pending"
    stored = world.db.get(PipelineRun, run.id)
    assert stored is not None and (stored.test_results_import or {})["reason"] == "stale"


@pytest.mark.parametrize(
    "finished_at",
    [_FIXTURE_WRITTEN + timedelta(hours=1), None],
    ids=["an-older-builds-artefacts", "finish-time-unknown"],
)
def test_stale_artefacts_not_proven_newer_stay_pending(
    world: _World, tmp_path: Path, finished_at: datetime | None
) -> None:
    _opt_in(world, tmp_path)
    run = _pipeline_run(world, run_id="a-later-invocation")
    run.finished_at = finished_at
    world.db.commit()
    world.db.expire_all()
    assert _import(world, run) == "pending"


def test_superseded_needs_stale_artefacts_with_aware_times() -> None:
    finished = _FIXTURE_WRITTEN - timedelta(hours=1)
    run = PipelineRun(finished_at=finished)
    later = _FIXTURE_WRITTEN
    assert importer._superseded(ExternalTestsUnavailable("stale", "x", later), run)
    assert not importer._superseded(ExternalTestsUnavailable("missing", "x", later), run)
    assert not importer._superseded(ExternalTestsUnavailable("stale", "x", None), run)
    naive = later.replace(tzinfo=None)
    assert not importer._superseded(ExternalTestsUnavailable("stale", "x", naive), run)
    assert not importer._superseded(ExternalTestsUnavailable("stale", "x", finished), run)


def test_malformed_artefacts_are_final(world: _World, tmp_path: Path) -> None:
    _opt_in(world, tmp_path, manifest=b"{not json")
    run = _pipeline_run(world)
    assert _import(world, run) == "unavailable"
    stored = world.db.get(PipelineRun, run.id)
    assert stored is not None and stored.test_results_pending_since is None
    assert (stored.test_results_import or {})["reason"] == "malformed"


def test_a_failed_read_is_retried_and_stores_no_error_text(world: _World, tmp_path: Path) -> None:
    _opt_in(world, tmp_path)
    world.dbt.secret_ref = "kv-dbt"
    world.db.commit()
    run = _pipeline_run(world)
    assert _import(world, run, raises=True) == "pending"
    stored = world.db.get(PipelineRun, run.id)
    assert stored is not None
    assert (stored.test_results_import or {})["detail"] == "read_failed"
    assert "s3cr3t" not in str(stored.test_results_import)


def test_turning_the_import_off_stops_the_retries_and_keeps_what_was_recorded(
    world: _World, tmp_path: Path
) -> None:
    _opt_in(world, tmp_path, artefacts=False)
    run = _pipeline_run(world)
    _import(world, run)
    world.dbt.config = {**world.dbt.config, "import_test_results": False}
    world.db.commit()
    assert _import(world, run) == "off"
    stored = world.db.get(PipelineRun, run.id)
    assert stored is not None and stored.test_results_pending_since is None
    state = stored.test_results_import or {}
    # Nothing retries it any more, so it no longer says pending.
    assert (state["status"], state["reason"], state["last_reason"]) == (
        "unavailable",
        "turned_off",
        "missing",
    )


def test_turning_the_import_off_keeps_an_imported_report(
    world: _World, tmp_path: Path, hooks: Any
) -> None:
    _opt_in(world, tmp_path)
    run = _pipeline_run(world)
    _import(world, run)
    world.dbt.config = {**world.dbt.config, "import_test_results": False}
    world.db.commit()
    assert _import(world, run) == "imported"
    stored = world.db.get(PipelineRun, run.id)
    assert stored is not None and (stored.test_results_import or {})["status"] == "imported"


def test_an_import_that_raises_is_retried_then_recorded_as_failed(
    world: _World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _opt_in(world, tmp_path)
    run = _pipeline_run(world)

    def broken(*_: Any, **__: Any) -> None:
        raise RuntimeError("bug")

    monkeypatch.setattr(importer, "import_batch", broken)
    assert _import(world, run) == "pending"
    stored = world.db.get(PipelineRun, run.id)
    assert stored is not None and stored.test_results_pending_since == NOW
    assert (stored.test_results_import or {})["reason"] == "import_error"

    assert _import(world, run, now=NOW + importer.PENDING_WINDOW) == "failed"
    stored = world.db.get(PipelineRun, run.id)
    assert stored is not None and stored.test_results_pending_since is None
    state = stored.test_results_import or {}
    assert (state["status"], state["last_reason"]) == ("failed", "import_error")


def test_a_partly_failed_import_is_retried_then_recorded_as_partial(
    world: _World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _opt_in(world, tmp_path)
    run = _pipeline_run(world)
    monkeypatch.setattr(
        importer, "import_batch", lambda *_, **__: importer.ImportReport(imported=3, failed=2)
    )
    assert _import(world, run) == "pending"
    stored = world.db.get(PipelineRun, run.id)
    assert stored is not None and stored.test_results_pending_since == NOW
    state = stored.test_results_import or {}
    assert (state["status"], state["reason"], state["failed"]) == ("pending", "partial", 2)

    assert _import(world, run, now=NOW + importer.PENDING_WINDOW) == "partial"
    stored = world.db.get(PipelineRun, run.id)
    assert stored is not None and stored.test_results_pending_since is None
    assert (stored.test_results_import or {})["status"] == "partial"


def test_an_invalid_config_is_final_at_once(world: _World, tmp_path: Path) -> None:
    _opt_in(world, tmp_path)
    world.dbt.config = {**world.dbt.config, "jobs": "not-a-list"}
    world.db.commit()
    run = _pipeline_run(world)
    assert _import(world, run) == "unavailable"
    stored = world.db.get(PipelineRun, run.id)
    assert stored is not None and stored.test_results_pending_since is None
    assert (stored.test_results_import or {})["reason"] == "config_invalid"


def test_a_slower_attempt_never_overwrites_a_final_outcome(world: _World) -> None:
    run = _pipeline_run(world)
    importer._record(world.db, run, pending_since=None, state={"status": "imported", "imported": 4})
    importer._record(world.db, run, pending_since=NOW, state={"status": "pending"})
    world.db.expire_all()
    stored = world.db.get(PipelineRun, run.id)
    assert stored is not None and stored.test_results_pending_since is None
    assert stored.test_results_import == {"status": "imported", "imported": 4}


def test_an_unknown_run_is_not_found(world: _World) -> None:
    assert (
        importer.import_pipeline_run(
            world.db, pipeline_run_id=uuid.uuid4(), secret_store=_secrets(), now=NOW
        )
        == "not_found"
    )


# ── the retry sweep ───────────────────────────────────────────────────────────


def test_the_sweep_retries_pending_runs_oldest_first_in_batches(
    world: _World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _opt_in(world, tmp_path, artefacts=False)
    older, newer = _pipeline_run(world, run_id="inv-a"), _pipeline_run(world, run_id="inv-b")
    _import(world, older, now=NOW - timedelta(hours=2))
    _import(world, newer, now=NOW - timedelta(hours=1))
    monkeypatch.setattr(importer, "RETRY_BATCH", 1)
    seen: list[uuid.UUID] = []
    real = importer.import_pipeline_run

    def recording(session: Any, *, pipeline_run_id: uuid.UUID, **kwargs: Any) -> str:
        seen.append(pipeline_run_id)
        return real(session, pipeline_run_id=pipeline_run_id, **kwargs)

    monkeypatch.setattr(importer, "import_pipeline_run", recording)
    assert importer.retry_pending(world.db, secret_store=_secrets(), now=NOW) == {"pending": 1}
    assert seen == [older.id]


def test_one_runs_failure_does_not_stop_the_sweep(
    world: _World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _opt_in(world, tmp_path, artefacts=False)
    first, second = _pipeline_run(world, run_id="inv-a"), _pipeline_run(world, run_id="inv-b")
    _import(world, first, now=NOW - timedelta(hours=2))
    _import(world, second, now=NOW - timedelta(hours=1))
    real = importer.import_pipeline_run

    def flaky(session: Any, *, pipeline_run_id: uuid.UUID, **kwargs: Any) -> str:
        if pipeline_run_id == first.id:
            raise RuntimeError("boom")
        return real(session, pipeline_run_id=pipeline_run_id, **kwargs)

    monkeypatch.setattr(importer, "import_pipeline_run", flaky)
    assert importer.retry_pending(world.db, secret_store=_secrets(), now=NOW) == {
        "error": 1,
        "pending": 1,
    }


def test_a_run_that_keeps_raising_is_given_up_after_the_window(
    world: _World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _opt_in(world, tmp_path, artefacts=False)
    run = _pipeline_run(world)
    _import(world, run, now=NOW)

    def broken(*_: Any, **__: Any) -> str:
        raise RuntimeError("db flake")

    monkeypatch.setattr(importer, "import_pipeline_run", broken)
    later = NOW + importer.PENDING_WINDOW
    assert importer.retry_pending(
        world.db, secret_store=_secrets(), now=later - timedelta(minutes=1)
    ) == {"error": 1}
    world.db.expire_all()
    stored = world.db.get(PipelineRun, run.id)
    assert stored is not None and stored.test_results_pending_since == NOW
    assert importer.retry_pending(world.db, secret_store=_secrets(), now=later) == {"error": 1}
    world.db.expire_all()
    stored = world.db.get(PipelineRun, run.id)
    assert stored is not None and stored.test_results_pending_since is None
    assert (stored.test_results_import or {})["reason"] == "retry_error"


def test_the_sweep_is_on_the_beat_schedule() -> None:
    entry = celery_app.conf.beat_schedule["retry-pending-test-results"]
    assert entry["task"] == "retry_pending_test_results"
    assert "retry_pending_test_results" in celery_app.tasks
    assert "import_test_results" in celery_app.tasks


def test_the_import_task_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_: Any, **__: Any) -> str:
        raise RuntimeError("db down")

    monkeypatch.setattr(importer, "import_pipeline_run", broken)
    assert tasks.import_test_results(str(uuid.uuid4())) == "error"
