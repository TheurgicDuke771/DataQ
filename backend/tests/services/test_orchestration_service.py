"""orchestration_service.record_pipeline_event tests against a real Postgres."""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from backend.app.db.models import (
    ORCHESTRATION_PROVIDERS,
    PIPELINE_RUN_ID_MAX_LENGTH,
    TRIGGER_PROVIDERS,
    TRIGGERED_BY_MAX_LENGTH,
    Connection,
    PipelineRun,
    Run,
    Suite,
    TriggerBinding,
    User,
)
from backend.app.orchestration.adf import AdfProvider
from backend.app.orchestration.base import RunUpdate
from backend.app.orchestration.dbt import DbtProvider
from backend.app.services.orchestration_service import (
    ingest_event,
    ingest_polled_runs,
    record_pipeline_event,
    trigger_marker,
)
from backend.app.services.test_results_import import import_marker
from backend.tests.support.fake_secret_store import FakeSecretStore

_ADF_CONFIG = {
    "subscription_id": "00000000-0000-0000-0000-000000000001",
    "resource_group": "rg-data",
    "factory_name": "example-adf-preprod",
    "tenant_id": "00000000-0000-0000-0000-0000000000aa",
    "client_id": "00000000-0000-0000-0000-0000000000bb",
}


def _user(db_session: Any) -> User:
    user = User(aad_object_id=uuid.uuid4().hex, email=f"dev-{uuid.uuid4().hex[:8]}@example.com")
    db_session.add(user)
    db_session.flush()
    return user


def _adf_connection(
    db_session: Any, *, env: str = "dev", factory: str = "example-adf-preprod"
) -> Connection:
    conn = Connection(
        name=f"adf-{env}",
        type="adf",
        env=env,
        config={**_ADF_CONFIG, "factory_name": factory},
        created_by=_user(db_session).id,
    )
    db_session.add(conn)
    db_session.commit()
    return conn


def _update(**overrides: Any) -> RunUpdate:
    base: dict[str, Any] = {
        "provider_run_id": "run-1",
        "pipeline_or_dag_id": "load_finance",
        "resource_name": "example-adf-preprod",
        "status": "failed",
        "failure_reason": "boom",
    }
    base.update(overrides)
    return RunUpdate(**base)


def test_records_pipeline_run_for_matching_factory(db_session: Any) -> None:
    conn = _adf_connection(db_session)
    run = record_pipeline_event(db_session, provider="adf", update=_update())

    assert run is not None
    assert run.connection_id == conn.id
    assert run.env == "dev"  # taken from the resolved connection
    assert run.provider == "adf"
    assert run.status == "failed"
    assert run.failure_reason == "boom"
    assert run.last_updated_at is not None


def test_unattributable_event_returns_none(db_session: Any) -> None:
    _adf_connection(db_session, factory="some-other-factory")
    run = record_pipeline_event(db_session, provider="adf", update=_update())
    assert run is None
    assert db_session.scalars(select(PipelineRun)).all() == []


def test_replay_is_idempotent_and_refreshes_status(db_session: Any) -> None:
    _adf_connection(db_session)
    first = record_pipeline_event(db_session, provider="adf", update=_update(status="running"))
    assert first is not None
    first_id = first.id

    # Same run id, later delivery with a terminal status → same row, updated.
    second = record_pipeline_event(
        db_session, provider="adf", update=_update(status="failed", failure_reason="late")
    )
    assert second is not None
    assert second.id == first_id  # no duplicate row
    assert len(db_session.scalars(select(PipelineRun)).all()) == 1
    assert second.status == "failed"
    assert second.failure_reason == "late"


def test_resolves_correct_connection_across_envs(db_session: Any) -> None:
    _adf_connection(db_session, env="dev", factory="factory-dev")
    _adf_connection(db_session, env="qa", factory="factory-qa")
    run = record_pipeline_event(
        db_session, provider="adf", update=_update(resource_name="factory-qa")
    )
    assert run is not None
    assert run.env == "qa"


def test_ambiguous_factory_picks_first_match(db_session: Any) -> None:
    # Two connections sharing a factory across envs is a misconfiguration (factory
    # names are globally unique in Azure); the service warns and resolves to one.
    _adf_connection(db_session, env="dev", factory="dup-factory")
    _adf_connection(db_session, env="qa", factory="dup-factory")
    run = record_pipeline_event(
        db_session, provider="adf", update=_update(resource_name="dup-factory")
    )
    assert run is not None
    assert run.env in ("dev", "qa")


# ───────────────────── ingest_event: enrichment + trigger (PR 8) ─────────────


class _FakeProvider:
    """Stand-in OrchestrationProvider: parse_event isn't used here; fetch_run_detail
    is driven by the test (returns a canned RunUpdate or raises).
    """

    provider = "adf"
    display_name = "Fake ADF"
    resource_config_key = "factory_name"
    pipelines_config_key = None
    multiple_per_env = False
    webhook_auth = AdfProvider.webhook_auth

    def __init__(
        self,
        detail: RunUpdate | None = None,
        raises: Exception | None = None,
        recent: list[RunUpdate] | None = None,
    ) -> None:
        self._detail = detail
        self._raises = raises
        self._recent = recent or []
        self.calls: list[str] = []

    def parse_event(self, payload: bytes, headers: Any) -> RunUpdate:  # pragma: no cover
        raise NotImplementedError

    def fetch_run_detail(self, config: Any, secret: str, provider_run_id: str) -> RunUpdate:
        self.calls.append(provider_run_id)
        if self._raises is not None:
            raise self._raises
        assert self._detail is not None
        return self._detail

    def list_recent_runs(self, config: Any, secret: str, since: Any) -> list[RunUpdate]:
        if self._raises is not None:
            raise self._raises
        return self._recent


def _adf_connection_with_secret(
    db_session: Any, *, factory: str = "example-adf-preprod"
) -> Connection:
    conn = _adf_connection(db_session, factory=factory)
    conn.secret_ref = f"conn-{conn.id}"
    db_session.commit()
    return conn


def _suite(db_session: Any, connection: Connection) -> Suite:
    suite = Suite(name="s1", connection_id=connection.id, created_by=connection.created_by)
    db_session.add(suite)
    db_session.commit()
    return suite


def _binding(
    db_session: Any, *, suite: Suite, pipeline: str, env: str, enabled: bool = True
) -> None:
    db_session.add(
        TriggerBinding(
            provider="adf",
            pipeline_or_dag_id=pipeline,
            env=env,
            suite_id=suite.id,
            enabled=enabled,
        )
    )
    db_session.commit()


# ── enrichment ──


def test_ingest_enriches_when_connection_has_credential(db_session: Any) -> None:
    _adf_connection_with_secret(db_session)
    enriched = _update(status="succeeded", failure_reason=None, provider_run_id="run-1")
    provider = _FakeProvider(detail=enriched)
    store = FakeSecretStore({f"conn-{db_session.scalars(select(Connection)).first().id}": "sp"})

    result = ingest_event(
        db_session, provider_impl=provider, update=_update(status="running"), secret_store=store
    )
    assert provider.calls == ["run-1"]  # fetch_run_detail was used
    assert result.pipeline_run is not None
    assert result.pipeline_run.status == "succeeded"  # authoritative detail won


def test_ingest_fails_soft_when_enrichment_raises(db_session: Any) -> None:
    _adf_connection_with_secret(db_session)
    provider = _FakeProvider(raises=RuntimeError("ARM unreachable"))
    cid = db_session.scalars(select(Connection)).first().id
    store = FakeSecretStore({f"conn-{cid}": "sp"})

    result = ingest_event(
        db_session, provider_impl=provider, update=_update(status="failed"), secret_store=store
    )
    # falls back to the parsed event rather than dropping it
    assert result.pipeline_run is not None
    assert result.pipeline_run.status == "failed"


def test_ingest_skips_enrichment_without_credential(db_session: Any) -> None:
    _adf_connection(db_session)  # no secret_ref
    provider = _FakeProvider(raises=AssertionError("must not be called"))
    result = ingest_event(
        db_session,
        provider_impl=provider,
        update=_update(status="failed"),
        secret_store=FakeSecretStore(),
    )
    assert provider.calls == []
    assert result.pipeline_run is not None


def test_ingest_unattributable_returns_empty_result(db_session: Any) -> None:
    provider = _FakeProvider()
    result = ingest_event(
        db_session,
        provider_impl=provider,
        update=_update(resource_name="unknown-factory"),
        secret_store=FakeSecretStore(),
    )
    assert result.pipeline_run is None
    assert result.triggered_runs == []


# ── trigger-on-success ──


def test_succeeded_run_triggers_bound_suite(db_session: Any) -> None:
    conn = _adf_connection(db_session)
    suite = _suite(db_session, conn)
    _binding(db_session, suite=suite, pipeline="load_finance", env="dev")
    provider = _FakeProvider()

    result = ingest_event(
        db_session,
        provider_impl=provider,
        update=_update(status="succeeded", provider_run_id="run-9"),
        secret_store=FakeSecretStore(),
    )
    assert len(result.triggered_runs) == 1
    run = db_session.scalars(select(Run)).one()
    assert run.suite_id == suite.id
    assert run.status == "queued"
    assert run.triggered_by == "adf:load_finance:run-9"


def test_trigger_is_idempotent_on_replay(db_session: Any) -> None:
    conn = _adf_connection(db_session)
    suite = _suite(db_session, conn)
    _binding(db_session, suite=suite, pipeline="load_finance", env="dev")
    provider = _FakeProvider()
    upd = _update(status="succeeded", provider_run_id="run-9")

    first = ingest_event(
        db_session, provider_impl=provider, update=upd, secret_store=FakeSecretStore()
    )
    second = ingest_event(
        db_session, provider_impl=provider, update=upd, secret_store=FakeSecretStore()
    )
    assert len(first.triggered_runs) == 1
    assert second.triggered_runs == []  # replay creates no second run
    assert len(db_session.scalars(select(Run)).all()) == 1


def test_duplicate_orchestration_marker_rejected_by_index(db_session: Any) -> None:
    """The partial unique index is the atomic guard behind ON CONFLICT (#308)."""
    conn = _adf_connection(db_session)
    suite = _suite(db_session, conn)
    marker = "adf:load_finance:run-9"
    db_session.add(Run(suite_id=suite.id, status="queued", triggered_by=marker))
    db_session.commit()

    with pytest.raises(IntegrityError):
        with db_session.begin_nested():
            db_session.add(Run(suite_id=suite.id, status="queued", triggered_by=marker))
            db_session.flush()


def test_repeatable_markers_are_exempt_from_dedup_index(db_session: Any) -> None:
    """manual/probe/schedule markers legitimately repeat for the same suite."""
    conn = _adf_connection(db_session)
    suite = _suite(db_session, conn)
    for marker in ("manual:user-1", "manual:user-1", "schedule:sch-1", "schedule:sch-1"):
        db_session.add(Run(suite_id=suite.id, status="queued", triggered_by=marker))
    db_session.commit()
    assert len(db_session.scalars(select(Run)).all()) == 4


def test_failed_run_does_not_trigger(db_session: Any) -> None:
    conn = _adf_connection(db_session)
    suite = _suite(db_session, conn)
    _binding(db_session, suite=suite, pipeline="load_finance", env="dev")
    result = ingest_event(
        db_session,
        provider_impl=_FakeProvider(),
        update=_update(status="failed"),
        secret_store=FakeSecretStore(),
    )
    assert result.triggered_runs == []
    assert db_session.scalars(select(Run)).all() == []


def test_disabled_binding_does_not_trigger(db_session: Any) -> None:
    conn = _adf_connection(db_session)
    suite = _suite(db_session, conn)
    _binding(db_session, suite=suite, pipeline="load_finance", env="dev", enabled=False)
    result = ingest_event(
        db_session,
        provider_impl=_FakeProvider(),
        update=_update(status="succeeded"),
        secret_store=FakeSecretStore(),
    )
    assert result.triggered_runs == []


def test_binding_for_other_pipeline_does_not_trigger(db_session: Any) -> None:
    conn = _adf_connection(db_session)
    suite = _suite(db_session, conn)
    _binding(db_session, suite=suite, pipeline="some_other_pipeline", env="dev")
    result = ingest_event(
        db_session,
        provider_impl=_FakeProvider(),
        update=_update(status="succeeded", pipeline_or_dag_id="load_finance"),
        secret_store=FakeSecretStore(),
    )
    assert result.triggered_runs == []


# ── #1186: env-mismatch near-miss signal ─────────────────────────────────── Confirmed live: two
# orchestrator connections sharing one resource across envs made a succeeded run attribute to the
# "wrong" env, and an enabled binding scoped to the other env never fired — silently.


def test_env_mismatch_logs_near_miss_and_writes_health_row(
    db_session: Any, monkeypatch: Any
) -> None:
    import structlog
    from structlog.testing import capture_logs

    from backend.app.db.models import WorkspaceHealth
    from backend.app.services import orchestration_service as svc_mod

    conn = _adf_connection(db_session, env="qa")  # the run resolves to env=qa
    suite = _suite(db_session, conn)
    _binding(db_session, suite=suite, pipeline="load_finance", env="dev")  # scoped to dev

    with capture_logs() as logs:
        # structlog caches a bound logger on first use.
        monkeypatch.setattr(
            svc_mod, "log", structlog.get_logger("backend.app.services.orchestration_service")
        )
        result = ingest_event(
            db_session,
            provider_impl=_FakeProvider(),
            update=_update(status="succeeded", provider_run_id="run-nm-1"),
            secret_store=FakeSecretStore(),
        )

    assert result.triggered_runs == []  # env mismatch — nothing fired

    near_miss_events = [e for e in logs if e["event"] == "trigger_binding_env_near_miss"]
    assert len(near_miss_events) == 1
    assert near_miss_events[0]["run_env"] == "qa"
    assert near_miss_events[0]["binding_env"] == "dev"
    assert near_miss_events[0]["pipeline_or_dag_id"] == "load_finance"

    rows = list(db_session.scalars(select(WorkspaceHealth)))
    assert len(rows) == 1
    assert rows[0].key.startswith("trigger_env_near_miss:")


def test_full_match_does_not_record_a_near_miss(db_session: Any) -> None:
    from backend.app.db.models import WorkspaceHealth

    conn = _adf_connection(db_session, env="dev")
    suite = _suite(db_session, conn)
    _binding(db_session, suite=suite, pipeline="load_finance", env="dev")  # matches exactly

    result = ingest_event(
        db_session,
        provider_impl=_FakeProvider(),
        update=_update(status="succeeded", provider_run_id="run-nm-2"),
        secret_store=FakeSecretStore(),
    )
    assert len(result.triggered_runs) == 1
    assert db_session.scalars(select(WorkspaceHealth)).all() == []


def test_no_binding_does_not_record_a_near_miss(db_session: Any) -> None:
    from backend.app.db.models import WorkspaceHealth

    _adf_connection(db_session, env="qa")  # no binding at all, in any env
    result = ingest_event(
        db_session,
        provider_impl=_FakeProvider(),
        update=_update(status="succeeded", provider_run_id="run-nm-3"),
        secret_store=FakeSecretStore(),
    )
    assert result.triggered_runs == []
    assert db_session.scalars(select(WorkspaceHealth)).all() == []


def test_disabled_mismatched_binding_does_not_record_a_near_miss(db_session: Any) -> None:
    from backend.app.db.models import WorkspaceHealth

    conn = _adf_connection(db_session, env="qa")
    suite = _suite(db_session, conn)
    # Same shape as the main near-miss test, but the OTHER env's binding is disabled — it wouldn't
    # fire even with the right env, so it's not a near-miss victim worth signalling.
    _binding(db_session, suite=suite, pipeline="load_finance", env="dev", enabled=False)

    result = ingest_event(
        db_session,
        provider_impl=_FakeProvider(),
        update=_update(status="succeeded", provider_run_id="run-nm-4"),
        secret_store=FakeSecretStore(),
    )
    assert result.triggered_runs == []
    assert db_session.scalars(select(WorkspaceHealth)).all() == []


def test_near_miss_upsert_dedupes_the_same_mismatch(db_session: Any) -> None:
    from backend.app.db.models import WorkspaceHealth

    conn = _adf_connection(db_session, env="qa")
    suite = _suite(db_session, conn)
    _binding(db_session, suite=suite, pipeline="load_finance", env="dev")

    ingest_event(
        db_session,
        provider_impl=_FakeProvider(),
        update=_update(status="succeeded", provider_run_id="run-nm-5"),
        secret_store=FakeSecretStore(),
    )
    first = db_session.scalar(select(WorkspaceHealth))
    first_key, first_updated_at = first.key, first.updated_at

    # A later poll re-observes the SAME (provider, dag, run_env, binding_env)
    # mismatch via a different run — must upsert the one row, not add a second.
    ingest_event(
        db_session,
        provider_impl=_FakeProvider(),
        update=_update(status="succeeded", provider_run_id="run-nm-6"),
        secret_store=FakeSecretStore(),
    )
    rows = list(db_session.scalars(select(WorkspaceHealth)))
    assert len(rows) == 1
    assert rows[0].key == first_key
    assert rows[0].updated_at >= first_updated_at


def test_near_miss_log_line_fires_only_on_first_occurrence(
    db_session: Any, monkeypatch: Any
) -> None:
    """The DB row dedupes via upsert regardless, but the log line must NOT fire
    on every occurrence — a persistently misconfigured pipeline succeeds (and
    re-triggers this check) every poll cycle, and warning every cycle forever is
    the #852 log-amplification shape this codebase already burned itself on.
    """
    import structlog
    from structlog.testing import capture_logs

    from backend.app.services import orchestration_service as svc_mod

    conn = _adf_connection(db_session, env="qa")
    suite = _suite(db_session, conn)
    _binding(db_session, suite=suite, pipeline="load_finance", env="dev")

    with capture_logs() as logs:
        monkeypatch.setattr(
            svc_mod, "log", structlog.get_logger("backend.app.services.orchestration_service")
        )
        ingest_event(
            db_session,
            provider_impl=_FakeProvider(),
            update=_update(status="succeeded", provider_run_id="run-nm-throttle-1"),
            secret_store=FakeSecretStore(),
        )
        ingest_event(
            db_session,
            provider_impl=_FakeProvider(),
            update=_update(status="succeeded", provider_run_id="run-nm-throttle-2"),
            secret_store=FakeSecretStore(),
        )

    near_miss_events = [e for e in logs if e["event"] == "trigger_binding_env_near_miss"]
    assert len(near_miss_events) == 1  # only the first ingestion logged it


def test_near_miss_signalled_via_the_poll_path_too(db_session: Any) -> None:
    # `_trigger_suites` is shared by both ingestion entry points — the near-miss
    # signal must fire whether the run arrived via webhook (above) or poll.
    from backend.app.db.models import WorkspaceHealth

    conn = _adf_connection(db_session, env="qa", factory="poll-near-miss-factory")
    suite = _suite(db_session, conn)
    _binding(db_session, suite=suite, pipeline="load_finance", env="dev")

    result = ingest_polled_runs(
        db_session,
        provider_impl=_FakeProvider(),
        connection=conn,
        updates=[
            _update(
                status="succeeded",
                provider_run_id="run-nm-poll-1",
                resource_name="poll-near-miss-factory",
            )
        ],
        skip_updated_since=datetime.now(UTC) - timedelta(minutes=15),
    )
    assert result.triggered_runs == []
    assert len(db_session.scalars(select(WorkspaceHealth)).all()) == 1


def test_near_miss_record_failure_is_fail_open_and_does_not_break_ingestion(
    db_session: Any, monkeypatch: Any
) -> None:
    """A DB error writing the diagnostic `workspace_health` row must never break the ingest path
    itself (mirrors `_dispatch_lineage_refresh`'s fail-open discipline) — otherwise a webhook
    whose pipeline_run was already correctly upserted would 500 back to the caller (ADR 0006:
    ack well-formed events), or a poll batch would abort mid-loop and silently drop every OTHER
    update it still had to process.
    """
    from backend.app.services import workspace_health_service

    def _boom(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("workspace_health write failed")

    # `orchestration_service` imports the MODULE (`from ... import workspace_health_service`)
    # and calls it via attribute access, so patching the module here reaches the call site.
    monkeypatch.setattr(workspace_health_service, "record_trigger_binding_env_near_miss", _boom)

    conn = _adf_connection(db_session, env="qa")
    suite = _suite(db_session, conn)
    _binding(db_session, suite=suite, pipeline="load_finance", env="dev")

    # Webhook path: must not raise, and the pipeline_run must still land.
    result = ingest_event(
        db_session,
        provider_impl=_FakeProvider(),
        update=_update(status="succeeded", provider_run_id="run-nm-fail-1"),
        secret_store=FakeSecretStore(),
    )
    assert result.pipeline_run is not None
    assert result.pipeline_run.status == "succeeded"
    assert result.triggered_runs == []

    # Poll path, multi-update batch: the first update's near-miss (write fails) must not stop the
    # SECOND, unrelated update in the same batch from being recorded.
    poll_result = ingest_polled_runs(
        db_session,
        provider_impl=_FakeProvider(),
        connection=conn,
        updates=[
            _update(status="succeeded", provider_run_id="run-nm-fail-2"),  # near-miss, write fails
            _update(
                status="succeeded",
                provider_run_id="run-nm-fail-3",
                pipeline_or_dag_id="no_binding_at_all",  # unrelated — no near-miss on this one
            ),
        ],
        skip_updated_since=datetime.now(UTC) - timedelta(minutes=15),
    )
    assert len(poll_result.pipeline_runs) == 2  # both updates recorded despite the failure


# ── cross-provider: Airflow resolves by base_url; enrichment is skipped ──


def test_ingest_airflow_resolves_by_base_url_and_skips_enrichment(db_session: Any) -> None:
    # AirflowProvider.fetch_run_detail raises NotImplementedError (its callback is authoritative),
    # so _maybe_enrich must skip silently even though the connection has a stored credential.
    from backend.app.orchestration.airflow import AirflowProvider

    user = _user(db_session)
    conn = Connection(
        name="airflow-dev",
        type="airflow",
        env="dev",
        config={"base_url": "https://airflow.example.com", "auth_type": "token"},
        created_by=user.id,
    )
    db_session.add(conn)
    db_session.commit()
    conn.secret_ref = f"conn-{conn.id}"
    db_session.commit()

    update = RunUpdate(
        provider_run_id="dag-run-1",
        pipeline_or_dag_id="load_finance",
        resource_name="https://airflow.example.com",
        status="succeeded",
    )
    result = ingest_event(
        db_session,
        provider_impl=AirflowProvider(),
        update=update,
        secret_store=FakeSecretStore({f"conn-{conn.id}": "token"}),
    )
    assert result.pipeline_run is not None
    assert result.pipeline_run.provider == "airflow"
    assert result.pipeline_run.env == "dev"  # resolved via base_url
    assert result.pipeline_run.status == "succeeded"


# ── polling ingestion (ingest_polled_runs) ──


def test_polled_succeeded_run_records_and_triggers(
    db_session: Any, stub_run_dispatch: list[str]
) -> None:
    conn = _adf_connection_with_secret(db_session)
    suite = _suite(db_session, conn)
    _binding(db_session, suite=suite, pipeline="load_finance", env=conn.env)
    since = datetime.now(UTC) - timedelta(minutes=15)

    result = ingest_polled_runs(
        db_session,
        provider_impl=_FakeProvider(),
        connection=conn,
        updates=[_update(status="succeeded", provider_run_id="run-poll-1")],
        skip_updated_since=since,
    )
    assert len(result.pipeline_runs) == 1
    assert result.pipeline_runs[0].status == "succeeded"
    assert len(result.triggered_runs) == 1  # binding fired
    assert result.skipped == 0
    # The ungate (#215): each triggered run is handed to Celery.
    assert stub_run_dispatch == [str(result.triggered_runs[0].id)]


def test_dispatch_broker_failure_marks_run_failed_with_finished_at(
    db_session: Any, monkeypatch: Any
) -> None:
    """If dispatch raises (broker down), the triggered run must not be left stuck
    'queued' — it's marked failed with a finished_at, mirroring the worker's
    terminal-failed shape so run-history views stay consistent (#215).
    """
    from backend.app.services import run_dispatch

    def _boom(_run_id: Any) -> None:
        raise RuntimeError("broker unreachable")

    monkeypatch.setattr(run_dispatch, "dispatch_run", _boom)

    conn = _adf_connection_with_secret(db_session)
    suite = _suite(db_session, conn)
    _binding(db_session, suite=suite, pipeline="load_finance", env=conn.env)
    since = datetime.now(UTC) - timedelta(minutes=15)

    result = ingest_polled_runs(
        db_session,
        provider_impl=_FakeProvider(),
        connection=conn,
        updates=[_update(status="succeeded", provider_run_id="run-broker-fail")],
        skip_updated_since=since,
    )
    assert len(result.triggered_runs) == 1
    run = db_session.get(Run, result.triggered_runs[0].id)
    assert run.status == "failed"
    assert run.finished_at is not None
    assert run.started_at is None  # never started — only dispatch failed


def test_polled_non_succeeded_run_is_recorded_not_triggered(
    db_session: Any, stub_run_dispatch: list[str]
) -> None:
    # All-status monitor poll (#490): a non-succeeded polled run is now *recorded*
    # in pipeline_runs, but must NOT trigger a suite (trigger-on-success only).
    conn = _adf_connection_with_secret(db_session)
    suite = _suite(db_session, conn)
    _binding(db_session, suite=suite, pipeline="load_finance", env=conn.env)
    result = ingest_polled_runs(
        db_session,
        provider_impl=_FakeProvider(),
        connection=conn,
        updates=[_update(status="failed", provider_run_id="run-poll-2")],
        skip_updated_since=datetime.now(UTC) - timedelta(minutes=15),
    )
    assert len(result.pipeline_runs) == 1
    assert result.pipeline_runs[0].status == "failed"
    assert result.triggered_runs == []  # failure recorded, never triggers
    assert stub_run_dispatch == []
    assert db_session.scalar(select(PipelineRun.id)) is not None


def test_polled_run_skipped_when_recently_updated(db_session: Any) -> None:
    conn = _adf_connection_with_secret(db_session)
    suite = _suite(db_session, conn)
    _binding(db_session, suite=suite, pipeline="load_finance", env=conn.env)
    update = _update(status="succeeded", provider_run_id="run-poll-3")

    # first poll lands the row (sets last_updated_at = now)
    first = ingest_polled_runs(
        db_session,
        provider_impl=_FakeProvider(),
        connection=conn,
        updates=[update],
        skip_updated_since=datetime.now(UTC) - timedelta(minutes=15),
    )
    assert len(first.pipeline_runs) == 1

    # a later poll whose window opened *before* that write skips the run
    second = ingest_polled_runs(
        db_session,
        provider_impl=_FakeProvider(),
        connection=conn,
        updates=[update],
        skip_updated_since=datetime.now(UTC) - timedelta(minutes=15),
    )
    assert second.pipeline_runs == []
    assert second.skipped == 1
    # only one run was ever triggered (no double-fire)
    assert len(list(db_session.scalars(select(Run)))) == 1


def test_polled_running_then_succeeded_is_not_skipped(
    db_session: Any, stub_run_dispatch: list[str]
) -> None:
    # #490 regression: a run first recorded as `running` has its last_updated_at inside the next
    # poll window, so the time-based skip WOULD drop it.
    conn = _adf_connection_with_secret(db_session)
    suite = _suite(db_session, conn)
    _binding(db_session, suite=suite, pipeline="load_finance", env=conn.env)
    window = datetime.now(UTC) - timedelta(minutes=15)

    running = ingest_polled_runs(
        db_session,
        provider_impl=_FakeProvider(),
        connection=conn,
        updates=[_update(status="running", provider_run_id="run-tr-1")],
        skip_updated_since=window,
    )
    assert running.pipeline_runs[0].status == "running"
    assert running.triggered_runs == []  # running never triggers

    succeeded = ingest_polled_runs(
        db_session,
        provider_impl=_FakeProvider(),
        connection=conn,
        updates=[_update(status="succeeded", provider_run_id="run-tr-1")],
        skip_updated_since=window,
    )
    assert succeeded.skipped == 0  # NOT skipped despite the recent running write
    assert succeeded.pipeline_runs[0].status == "succeeded"
    assert len(succeeded.triggered_runs) == 1  # the transition fires the trigger
    assert stub_run_dispatch == [str(succeeded.triggered_runs[0].id)]  # handed to the broker


# ── lineage refresh hook (#759): dbt success dispatches an async refresh ─────── The refresh moved
# OFF the webhook/poll path into the `refresh_dbt_lineage` Celery task (fetch+parse+refresh in the
# worker, own session) — so these hook tests assert the *dispatch* (send_task with the right args),
# not the parse/refresh itself.


class _SendTaskSpy:
    """Captures `celery_app.send_task` calls the dispatcher makes (fail-open)."""

    def __init__(self, raises: Exception | None = None) -> None:
        self.calls: list[tuple[str, list[Any]]] = []
        self._raises = raises

    def __call__(self, name: str, *, args: list[Any] | None = None, **_: Any) -> None:
        self.calls.append((name, args or []))
        if self._raises is not None:
            raise self._raises


def _spy_send_task(monkeypatch: Any, raises: Exception | None = None) -> _SendTaskSpy:
    from backend.app.worker import celery_app as celery_mod

    spy = _SendTaskSpy(raises=raises)
    monkeypatch.setattr(celery_mod.celery_app, "send_task", spy)
    return spy


class _FakeDbtProvider:
    """dbt-shaped provider exposing the OPTIONAL `read_manifest` capability."""

    provider = "dbt"
    display_name = "Fake dbt"
    resource_config_key = "project_name"
    pipelines_config_key = "jobs"
    multiple_per_env = True
    webhook_auth = DbtProvider.webhook_auth

    def __init__(self, manifest: bytes | None = b"{}") -> None:
        self._manifest = manifest

    def parse_event(self, payload: bytes, headers: Any) -> RunUpdate:  # pragma: no cover
        raise NotImplementedError

    def fetch_run_detail(self, config: Any, secret: str, provider_run_id: str) -> RunUpdate:
        raise NotImplementedError  # artifacts authoritative → _maybe_enrich skips

    def list_recent_runs(self, config: Any, secret: str, since: Any) -> list[RunUpdate]:
        return []  # pragma: no cover — poll path unused in these hook tests

    def read_manifest(self, config: Any, secret: str, job: str) -> bytes | None:
        return self._manifest


def _dbt_connection(db_session: Any, *, project: str = "dataq_lineage") -> Connection:
    conn = Connection(
        name=f"dbt-{project}",
        type="dbt",
        env="dev",
        config={"project_name": project, "artifacts_uri": "file:///x", "jobs": ["j"]},
        created_by=_user(db_session).id,
    )
    db_session.add(conn)
    db_session.commit()
    conn.secret_ref = f"conn-{conn.id}"
    db_session.commit()
    return conn


def _dbt_update(status: str = "succeeded", *, job: str = "j", run_id: str = "inv-1") -> RunUpdate:
    return RunUpdate(
        provider_run_id=run_id,
        pipeline_or_dag_id=job,
        resource_name="dataq_lineage",
        status=status,
    )


def test_dbt_success_dispatches_lineage_refresh(db_session: Any, monkeypatch: Any) -> None:
    conn = _dbt_connection(db_session)
    spy = _spy_send_task(monkeypatch)

    result = ingest_event(
        db_session,
        provider_impl=_FakeDbtProvider(),
        update=_dbt_update("succeeded", job="j"),
        secret_store=FakeSecretStore({f"conn-{conn.id}": "sas"}),
    )

    assert result.pipeline_run is not None
    # dispatched by name with (connection_id, job) — no inline fetch/parse/refresh.
    assert spy.calls == [("refresh_dbt_lineage", [str(conn.id), "j"])]


def test_dbt_failure_does_not_dispatch_lineage(db_session: Any, monkeypatch: Any) -> None:
    conn = _dbt_connection(db_session)
    spy = _spy_send_task(monkeypatch)

    ingest_event(
        db_session,
        provider_impl=_FakeDbtProvider(),
        update=_dbt_update("failed"),
        secret_store=FakeSecretStore({f"conn-{conn.id}": "sas"}),
    )
    # A failure asks for the pipeline signals now (#3097); it never refreshes lineage or triggers.
    assert spy.calls == [("check_pipeline_baselines", [])]


def test_airflow_success_does_not_dispatch_lineage(db_session: Any, monkeypatch: Any) -> None:
    # AirflowProvider has no `read_manifest` → the hook is a no-op (no branching).
    from backend.app.orchestration.airflow import AirflowProvider

    user = _user(db_session)
    conn = Connection(
        name="airflow-dev",
        type="airflow",
        env="dev",
        config={"base_url": "https://airflow.example.com", "auth_type": "token"},
        created_by=user.id,
    )
    db_session.add(conn)
    db_session.commit()
    conn.secret_ref = f"conn-{conn.id}"
    db_session.commit()
    spy = _spy_send_task(monkeypatch)

    ingest_event(
        db_session,
        provider_impl=AirflowProvider(),
        update=RunUpdate(
            provider_run_id="dag-run-1",
            pipeline_or_dag_id="load_finance",
            resource_name="https://airflow.example.com",
            status="succeeded",
        ),
        secret_store=FakeSecretStore({f"conn-{conn.id}": "token"}),
    )
    assert spy.calls == []


def test_lineage_dispatch_failure_does_not_break_ingestion(
    db_session: Any, monkeypatch: Any
) -> None:
    conn = _dbt_connection(db_session)
    # Broker down: send_task raises — the dispatcher must swallow it (fail-open).
    _spy_send_task(monkeypatch, raises=RuntimeError("broker unreachable"))

    result = ingest_event(
        db_session,
        provider_impl=_FakeDbtProvider(),
        update=_dbt_update("succeeded"),
        secret_store=FakeSecretStore({f"conn-{conn.id}": "sas"}),
    )
    assert result.pipeline_run is not None
    assert result.pipeline_run.status == "succeeded"


def test_polled_dbt_success_dispatches_deduped_per_job(db_session: Any, monkeypatch: Any) -> None:
    # A poll can surface several succeeded runs of the SAME job; the manifest is
    # per-job, so only one refresh is dispatched for that job in the batch.
    conn = _dbt_connection(db_session)
    spy = _spy_send_task(monkeypatch)
    since = datetime.now(UTC) - timedelta(minutes=15)

    ingest_polled_runs(
        db_session,
        provider_impl=_FakeDbtProvider(),
        connection=conn,
        updates=[
            _dbt_update("succeeded", job="j", run_id="inv-a"),
            _dbt_update("succeeded", job="j", run_id="inv-b"),  # same job → deduped
            _dbt_update("succeeded", job="k", run_id="inv-c"),  # different job → 2nd
        ],
        skip_updated_since=since,
    )
    assert spy.calls == [
        ("refresh_dbt_lineage", [str(conn.id), "j"]),
        ("refresh_dbt_lineage", [str(conn.id), "k"]),
    ]


def test_a_polled_failure_asks_for_the_pipeline_signals_once_per_poll(
    db_session: Any, monkeypatch: Any
) -> None:
    """#3097: the polling door is the webhook's sibling: a failure it records is evaluated now,
    and one request covers every pipeline in the batch (the tick evaluates them all)."""
    conn = _adf_connection_with_secret(db_session)
    spy = _spy_send_task(monkeypatch)
    ingest_polled_runs(
        db_session,
        provider_impl=_FakeProvider(),
        connection=conn,
        updates=[
            _update(status="failed", provider_run_id="run-f1"),
            _update(status="failed", provider_run_id="run-f2"),
        ],
        skip_updated_since=datetime.now(UTC) - timedelta(minutes=15),
    )
    assert spy.calls == [("check_pipeline_baselines", [])]


def test_a_polled_failure_is_evaluated_after_the_whole_batch_is_stored(
    db_session: Any, monkeypatch: Any
) -> None:
    """A rerun that succeeded in the same poll must be stored before the sweep runs, or the
    sweep alerts a failure the batch already recovered."""
    from backend.app.worker import celery_app as celery_mod

    conn = _adf_connection_with_secret(db_session)
    stored_at_send: list[list[str]] = []

    def _send(name: str, *args: Any, **kwargs: Any) -> None:
        stored_at_send.append(sorted(db_session.scalars(select(PipelineRun.provider_run_id)).all()))

    monkeypatch.setattr(celery_mod.celery_app, "send_task", _send)
    ingest_polled_runs(
        db_session,
        provider_impl=_FakeProvider(),
        connection=conn,
        updates=[
            _update(status="failed", provider_run_id="run-f1"),
            _update(status="succeeded", provider_run_id="run-ok"),
        ],
        skip_updated_since=datetime.now(UTC) - timedelta(minutes=15),
    )
    assert stored_at_send and all("run-ok" in ids for ids in stored_at_send)


def test_a_baseline_request_that_cannot_be_sent_does_not_fail_the_ingest(
    db_session: Any, monkeypatch: Any
) -> None:
    conn = _dbt_connection(db_session)
    _spy_send_task(monkeypatch, raises=RuntimeError("broker down"))
    result = ingest_event(
        db_session,
        provider_impl=_FakeDbtProvider(),
        update=_dbt_update("failed"),
        secret_store=FakeSecretStore({f"conn-{conn.id}": "sas"}),
    )
    assert result.pipeline_run is not None and result.pipeline_run.status == "failed"


def test_one_unstorable_polled_run_does_not_cost_the_batch_its_others(db_session: Any) -> None:
    """Every poll while the run was in the window used to fail on it, so nothing recovered."""
    conn = _adf_connection(db_session)
    result = ingest_polled_runs(
        db_session,
        provider_impl=_FakeProvider(),
        connection=conn,
        updates=[
            _update(provider_run_id="long-reason", failure_reason="x" * 5000),
            _update(provider_run_id="bad\x00id"),
            _update(provider_run_id="r" * 257),
            _update(provider_run_id="good"),
        ],
        skip_updated_since=datetime.now(UTC) - timedelta(minutes=15),
    )
    assert [r.provider_run_id for r in result.pipeline_runs] == ["long-reason", "good"]
    assert result.skipped == 2


def test_an_enriched_run_with_an_unstorable_id_falls_back_to_the_event(db_session: Any) -> None:
    conn = _adf_connection_with_secret(db_session)
    result = ingest_event(
        db_session,
        provider_impl=_FakeProvider(detail=_update(pipeline_or_dag_id="p" * 257)),
        update=_update(),
        secret_store=FakeSecretStore({f"conn-{conn.id}": "sp"}),
    )
    assert result.pipeline_run is not None
    assert result.pipeline_run.pipeline_or_dag_id == "load_finance"


def test_a_failure_reason_at_the_column_limit_is_kept_whole() -> None:
    assert _update(failure_reason="x" * 2048).failure_reason == "x" * 2048
    assert _update(failure_reason=None).failure_reason is None


_LONGEST_PIPELINE = "p" * PIPELINE_RUN_ID_MAX_LENGTH
_LONGEST_RUN = "r" * PIPELINE_RUN_ID_MAX_LENGTH


def test_every_marker_of_the_longest_ids_fits_the_column() -> None:
    markers = [trigger_marker(p, _LONGEST_PIPELINE, _LONGEST_RUN) for p in TRIGGER_PROVIDERS]
    markers += [import_marker(p, _LONGEST_PIPELINE, _LONGEST_RUN) for p in ORCHESTRATION_PROVIDERS]
    assert max(map(len, markers)) <= TRIGGERED_BY_MAX_LENGTH


@pytest.mark.parametrize("door", ["event", "poll"])
def test_a_run_with_the_longest_ids_starts_its_bound_suite(
    db_session: Any, door: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A marker longer than 256 used to fail the insert: the suite never started, and a poll
    lost the runs after it."""
    from backend.app.worker.celery_app import celery_app

    monkeypatch.setattr(celery_app, "send_task", lambda *a, **k: None)
    conn = _adf_connection(db_session)
    suite = _suite(db_session, conn)
    _binding(db_session, suite=suite, pipeline=_LONGEST_PIPELINE, env=conn.env)
    update = _update(
        pipeline_or_dag_id=_LONGEST_PIPELINE, provider_run_id=_LONGEST_RUN, status="succeeded"
    )
    if door == "event":
        ingest_event(
            db_session,
            provider_impl=_FakeProvider(),
            update=update,
            secret_store=FakeSecretStore({}),
        )
    else:
        result = ingest_polled_runs(
            db_session,
            provider_impl=_FakeProvider(),
            connection=conn,
            updates=[update, _update(provider_run_id="next")],
            skip_updated_since=datetime.now(UTC) - timedelta(minutes=15),
        )
        assert len(result.pipeline_runs) == 2
    run = db_session.scalars(select(Run).where(Run.suite_id == suite.id)).one()
    assert run.triggered_by == trigger_marker("adf", _LONGEST_PIPELINE, _LONGEST_RUN)
