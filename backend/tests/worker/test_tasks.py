"""Tests for the run_suite Celery task orchestration."""

import uuid
from collections import Counter
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy import Select
from sqlalchemy.orm import Session

from backend.app.datasources.base import CheckOutcome, CheckSpec, SuiteOutcome
from backend.app.datasources.flatfile import BatchNotFoundError
from backend.app.db.models import Check, Connection, Result, Run, Suite
from backend.app.lineage import dispatch as lineage_dispatch
from backend.app.services import run_service, run_target
from backend.app.worker import tasks


class FakeSession:
    def __init__(
        self,
        *,
        run: Run | None = None,
        suite: Suite | None = None,
        connection: Connection | None = None,
        checks: tuple[Check, ...] = (),
    ) -> None:
        self._objs: dict[type, Any] = {Run: run, Suite: suite, Connection: connection}
        self._checks = list(checks)
        self.added: list[Any] = []
        self.commits = 0
        self.rollbacks = 0
        self.executed: list[Any] = []
        self.closed = False

    def get(self, model: type, pk: Any, with_for_update: bool = False) -> Any:
        # `with_for_update` is how the credential-health seam row-locks a connection
        # for its bookkeeping write (#1697). Accepting it keeps this double faithful:
        # without it the seam raises, and the resulting rollback silently discarded the
        # run's results — a green-looking double hiding a real behaviour change.
        return self._objs.get(model)

    def scalars(self, _stmt: Any) -> Any:
        return iter(self._checks)

    def scalar(self, _stmt: Any) -> Any:
        """`run_service._cancelled_mid_run` reads the status column (#318). This
        double never simulates a concurrent cancel, so the run stays running.
        """
        run = self._objs.get(Run)
        return getattr(run, "status", None)

    def execute(self, _stmt: Any) -> Any:
        """Stands in for the two Core statements the run path issues (#318): the conditional
        succeeded-flip UPDATE and the discard DELETE. Reporting ``rowcount=1`` means the flip
        always wins here, which matches `scalar` above never reporting a cancel — the two must
        agree or the double describes a state the DB could not be in.
        """
        self.executed.append(_stmt)
        if isinstance(_stmt, Select):  # the status histogram a succeeded run records (#2348)
            counts = Counter((r.run_id, r.status) for r in self.added if isinstance(r, Result))
            return SimpleNamespace(all=lambda: [(rid, st, n) for (rid, st), n in counts.items()])
        return SimpleNamespace(rowcount=1)

    def flush(self) -> None:
        pass

    def add_all(self, rows: list[Any]) -> None:
        self.added.extend(rows)

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        self.rollbacks += 1
        self.added.clear()

    def refresh(self, obj: object, *, with_for_update: bool = False) -> None:
        pass  # no-op reload, also the locked re-read `still_non_terminal` makes

    def close(self) -> None:
        self.closed = True

    def get_bind(self) -> None:
        return None


def _sess(session: FakeSession) -> Session:
    """Type a ``FakeSession`` test double as ``Session`` for ``_run_suite``'s
    signature (tests keep the ``FakeSession`` ref for `.added`/`.closed` asserts).
    """
    return cast(Session, session)


class FakeRunner:
    def __init__(self, outcome: SuiteOutcome) -> None:
        self._outcome = outcome
        self.table: str | None = None

    def run_checks(
        self,
        *,
        table: str,
        schema: str | None,
        checks: list[CheckSpec],
        index_columns: list[str] | None = None,
    ) -> SuiteOutcome:
        self.table = table
        return self._outcome


def _graph(n_checks: int = 1) -> tuple[Run, Suite, Connection, tuple[Check, ...]]:
    suite_id = uuid.uuid4()
    conn_id = uuid.uuid4()
    user_id = uuid.uuid4()
    run = Run(id=uuid.uuid4(), suite_id=suite_id, status="queued")
    suite = Suite(
        id=suite_id,
        name="probe",
        connection_id=conn_id,
        created_by=user_id,
        target={"table": "ORDERS"},
    )
    connection = Connection(
        id=conn_id,
        name="probe-sf",
        type="snowflake",
        env="dev",
        config={"account": "a"},
        secret_ref="snowflake-dev",
        created_by=user_id,
    )
    checks = tuple(
        Check(
            id=uuid.uuid4(),
            suite_id=suite_id,
            name=f"c{i}",
            kind="expectation",
            expectation_type="x",
            config={},
        )
        for i in range(n_checks)
    )
    return run, suite, connection, checks


# ───────────────────────── happy path ──────────────────────────────


def test_run_suite_executes_and_persists(monkeypatch: pytest.MonkeyPatch) -> None:
    run, suite, connection, checks = _graph(2)
    session = FakeSession(run=run, suite=suite, connection=connection, checks=checks)
    runner = FakeRunner(
        SuiteOutcome(
            success=True,
            checks=[CheckOutcome("x", success=True), CheckOutcome("x", success=True)],
        )
    )
    monkeypatch.setattr(tasks, "build_check_runner", lambda **_kw: runner)

    status = tasks._run_suite(_sess(session), run_id=run.id)

    assert status == "succeeded"
    assert run.status == "succeeded"
    assert len(session.added) == 2


def test_run_suite_executes_only_the_checks_the_run_is_given(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The fake session returns every check for any query, so the filter itself is
    proven against Postgres in `test_check_enabled.py`; this proves the worker asks."""
    run, suite, connection, checks = _graph(2)
    session = FakeSession(run=run, suite=suite, connection=connection, checks=checks)
    runner = FakeRunner(SuiteOutcome(success=True, checks=[CheckOutcome("x", success=True)]))
    monkeypatch.setattr(tasks, "build_check_runner", lambda **_kw: runner)
    asked: list[Any] = []

    def only_the_first(_session: Any, suite_id: Any) -> list[Check]:
        asked.append(suite_id)
        return [checks[0]]

    monkeypatch.setattr(run_service, "runnable_checks", only_the_first)

    status = tasks._run_suite(_sess(session), run_id=run.id)

    assert status == "succeeded"
    assert asked == [suite.id]
    assert [row.check_id for row in session.added] == [checks[0].id]


def test_run_suite_unity_catalog_threads_target_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    """A Unity Catalog suite resolves its `catalog` (+ schema/table) from the target (#215) and
    threads it to the runner builder + the runner — the worker glue between `resolve_target` and
    `build_check_runner` that the registry/runner unit tests can't cover on their own.
    """
    run, suite, connection, checks = _graph(1)
    connection.type = "unity_catalog"
    connection.config = {
        "workspace_url": "https://adb-1.2.azuredatabricks.net",
        "warehouse_id": "w",
    }
    suite.target = {"catalog": "main", "schema": "sales", "table": "orders"}
    session = FakeSession(run=run, suite=suite, connection=connection, checks=checks)
    runner = FakeRunner(SuiteOutcome(success=True, checks=[CheckOutcome("x", success=True)]))
    captured: dict[str, Any] = {}

    def _capture(**kwargs: Any) -> FakeRunner:
        captured.update(kwargs)
        return runner

    monkeypatch.setattr(tasks, "build_check_runner", _capture)

    status = tasks._run_suite(_sess(session), run_id=run.id)

    assert status == "succeeded"
    assert captured["conn_type"] == "unity_catalog"
    assert captured["catalog"] == "main"  # resolved from the suite target, not hardcoded
    assert runner.table == "orders"  # catalog.schema.table → table rides the runner slot
    assert len(session.added) == 1


def test_run_suite_builds_the_value_signal_gate_from_policy_and_tags(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#2014: the gate the SQL lanes consult is built from the suite's column policy AND the
    asset's warehouse tags as they stand at run time — not from either alone."""
    from backend.app.db.models import Asset
    from backend.app.services import column_tags

    run, suite, connection, checks = _graph(1)
    suite.column_policy = {"pii_columns": ["email"], "identifier_column": "order_id"}
    asset = Asset(id=uuid.uuid4(), column_tags={"field_7": "restricted"})
    suite.asset_id = asset.id
    session = FakeSession(run=run, suite=suite, connection=connection, checks=checks)
    session._objs[Asset] = asset
    monkeypatch.setattr(column_tags, "refresh_asset_column_tags", lambda *_a, **_k: None)
    monkeypatch.setattr(
        tasks, "build_check_runner", lambda **_kw: FakeRunner(SuiteOutcome(True, []))
    )
    captured: dict[str, Any] = {}
    monkeypatch.setattr(run_service, "execute_run", lambda *_a, **kw: captured.update(kw))

    tasks._run_suite(_sess(session), run_id=run.id)

    gate = captured["value_signal_gate"]
    assert captured["index_columns"] == ["order_id"]
    assert gate("email") is False  # policy decides
    assert gate("field_7") is False  # warehouse tag decides
    assert gate("order_id") is True  # identifier: the values decide
    assert gate("channel") is True


# ───────────────────────── failure paths ───────────────────────────


def test_run_suite_missing_run_returns_not_found() -> None:
    session = FakeSession(run=None)
    status = tasks._run_suite(_sess(session), run_id=uuid.uuid4())
    assert status == "not_found"


def test_run_suite_missing_connection_marks_failed() -> None:
    run, suite, _conn, checks = _graph(1)
    session = FakeSession(run=run, suite=suite, connection=None, checks=checks)
    status = tasks._run_suite(_sess(session), run_id=run.id)
    assert status == "failed"
    assert run.status == "failed"
    assert run.finished_at is not None
    assert session.added == []


def test_run_suite_runner_build_failure_marks_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    run, suite, connection, checks = _graph(1)
    run.queued_reason = "starting"  # picked up by this worker (#2638)
    session = FakeSession(run=run, suite=suite, connection=connection, checks=checks)

    def _boom(**_kw: Any) -> Any:
        raise ValueError("Snowflake connection requires secret_ref for the password")

    monkeypatch.setattr(tasks, "build_check_runner", _boom)

    status = tasks._run_suite(_sess(session), run_id=run.id)
    assert status == "failed"
    assert run.status == "failed"
    assert run.queued_reason is None  # a failed run is not one a worker is starting
    # Setup failures carry a redaction-safe reason too (#605) — the raw adapter
    # text (which may name secret_ref / credentials) never rides out on it.
    assert run.failure_reason
    assert "secret_ref" not in run.failure_reason


def test_run_suite_invalid_connection_config_marks_failed() -> None:
    """Real adapter path: a connection.config that fails SnowflakeConfig
    validation (missing required fields) drives the run to failed, not a crash.
    """
    run, suite, connection, checks = _graph(1)
    connection.config = {}  # missing account/user/database/schema/warehouse
    session = FakeSession(run=run, suite=suite, connection=connection, checks=checks)
    # build_check_runner is NOT monkeypatched here — real SnowflakeConfig
    # validation runs and raises, exercising the task's setup-failure handling.
    status = tasks._run_suite(_sess(session), run_id=run.id)
    assert status == "failed"
    assert run.status == "failed"


def test_run_suite_targetless_suite_marks_failed() -> None:
    """A suite with no `target` (#215) can't resolve a table → the run fails
    cleanly (suite_target_invalid) instead of running against an unknown table.
    """
    run, suite, connection, checks = _graph(1)
    suite.target = None
    session = FakeSession(run=run, suite=suite, connection=connection, checks=checks)
    status = tasks._run_suite(_sess(session), run_id=run.id)
    assert status == "failed"
    assert run.status == "failed"
    assert session.added == []  # never reached execution


def test_run_suite_refuses_an_imported_suite(monkeypatch: pytest.MonkeyPatch) -> None:
    """A queued run of an imported suite (ADR 0057) fails before any runner is built: the
    dispatch paths refuse to create one, and the worker refuses one that got through."""
    run, suite, connection, checks = _graph(1)
    suite.origin = "imported"
    session = FakeSession(run=run, suite=suite, connection=connection, checks=checks)

    built: list[Any] = []
    monkeypatch.setattr(tasks, "build_check_runner", lambda **kw: built.append(kw))

    status = tasks._run_suite(_sess(session), run_id=run.id)

    assert status == "failed"
    assert run.status == "failed"
    assert built == []  # the run path's own catch would hide a raise here
    assert session.added == []


def test_run_suite_already_cancelled_skips_execution(monkeypatch: pytest.MonkeyPatch) -> None:
    """A run cancelled while queued (cooperative cancel, A2): the worker sees the
    'cancelled' status on pickup and skips — no runner built, nothing persisted,
    status left cancelled.
    """
    run, suite, connection, checks = _graph(1)
    run.status = "cancelled"
    session = FakeSession(run=run, suite=suite, connection=connection, checks=checks)
    called = False

    def _should_not_run(**_kw: Any) -> Any:
        nonlocal called
        called = True
        raise AssertionError("runner must not be built for a cancelled run")

    monkeypatch.setattr(tasks, "build_check_runner", _should_not_run)

    status = tasks._run_suite(_sess(session), run_id=run.id)
    assert status == "cancelled"
    assert run.status == "cancelled"
    assert called is False
    assert session.added == []


# ───────────────────────── flat-file batch (A4) ────────────────────


def _flatfile_batch_graph() -> tuple[Run, Suite, Connection, tuple[Check, ...]]:
    run, suite, connection, checks = _graph(2)
    connection.type = "s3"
    connection.config = {"bucket": "b", "region": "r"}
    suite.target = {"prefix": "orders/", "pattern": r"orders_(\d+)\.csv"}
    return run, suite, connection, checks


def test_run_suite_batch_target_materialized_to_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """A flat-file batch target is materialized to a concrete path (live listing)
    and that resolved path is what the runner executes against.
    """
    run, suite, connection, checks = _flatfile_batch_graph()
    session = FakeSession(run=run, suite=suite, connection=connection, checks=checks)
    runner = FakeRunner(
        SuiteOutcome(
            success=True, checks=[CheckOutcome("x", success=True), CheckOutcome("x", success=True)]
        )
    )
    monkeypatch.setattr(tasks, "build_check_runner", lambda **_kw: runner)
    monkeypatch.setattr(
        run_target, "materialize_path", lambda *a, **k: "orders/orders_20260601.csv"
    )

    status = tasks._run_suite(_sess(session), run_id=run.id)

    assert status == "succeeded"
    assert runner.table == "orders/orders_20260601.csv"  # ran against the resolved batch file
    assert len(session.added) == 2


def test_run_suite_missing_batch_skips_without_running(monkeypatch: pytest.MonkeyPatch) -> None:
    """A genuinely-absent batch (BatchNotFoundError) is a skip, not a failure
    (#122): every check gets a `skip` Result, the run succeeds, and the adapter
    is never executed.
    """
    run, suite, connection, checks = _flatfile_batch_graph()
    session = FakeSession(run=run, suite=suite, connection=connection, checks=checks)
    runner = FakeRunner(SuiteOutcome(success=True, checks=[]))
    monkeypatch.setattr(tasks, "build_check_runner", lambda **_kw: runner)

    def _missing(*_a: Any, **_k: Any) -> str:
        raise BatchNotFoundError("no files matched")

    monkeypatch.setattr(run_target, "materialize_path", _missing)

    status = tasks._run_suite(_sess(session), run_id=run.id)

    assert status == "succeeded"
    assert run.status == "succeeded"
    assert runner.table is None  # adapter never invoked
    assert len(session.added) == 2
    assert all(r.status == "skip" for r in session.added)
    assert all(r.observed_value == {"reason": "batch_not_found"} for r in session.added)


def test_run_suite_batch_listing_failure_marks_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    """A transport/listing error during materialization (not a missing batch) is a
    real failure, not a skip.
    """
    run, suite, connection, checks = _flatfile_batch_graph()
    session = FakeSession(run=run, suite=suite, connection=connection, checks=checks)
    monkeypatch.setattr(tasks, "build_check_runner", lambda **_kw: FakeRunner(None))  # type: ignore[arg-type]

    def _boom(*_a: Any, **_k: Any) -> str:
        raise RuntimeError("S3 unreachable")

    monkeypatch.setattr(run_target, "materialize_path", _boom)

    status = tasks._run_suite(_sess(session), run_id=run.id)

    assert status == "failed"
    assert run.status == "failed"
    assert run.finished_at is not None
    assert session.added == []


# ───────────────────────── runner lifecycle (#427) ─────────────────────────


class ClosableFakeRunner(FakeRunner):
    def __init__(self, outcome: SuiteOutcome) -> None:
        super().__init__(outcome)
        self.closed = 0

    def close(self) -> None:
        self.closed += 1


def test_run_suite_closes_runner_after_success(monkeypatch: pytest.MonkeyPatch) -> None:
    # The runner's shared engine pool (#427) must be released when the run ends.
    run, suite, connection, checks = _graph(1)
    session = FakeSession(run=run, suite=suite, connection=connection, checks=checks)
    runner = ClosableFakeRunner(
        SuiteOutcome(success=True, checks=[CheckOutcome("x", success=True)])
    )
    monkeypatch.setattr(tasks, "build_check_runner", lambda **_kw: runner)

    assert tasks._run_suite(_sess(session), run_id=run.id) == "succeeded"
    assert runner.closed == 1


def test_run_suite_closes_runner_even_when_materialize_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run, suite, connection, checks = _graph(1)
    session = FakeSession(run=run, suite=suite, connection=connection, checks=checks)
    runner = ClosableFakeRunner(
        SuiteOutcome(success=True, checks=[CheckOutcome("x", success=True)])
    )
    monkeypatch.setattr(tasks, "build_check_runner", lambda **_kw: runner)

    def _boom(*_a: Any, **_k: Any) -> str:
        raise RuntimeError("S3 unreachable")

    monkeypatch.setattr(run_target, "materialize_path", _boom)

    assert tasks._run_suite(_sess(session), run_id=run.id) == "failed"
    assert runner.closed == 1


def test_run_suite_closes_runner_when_execute_run_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The propagating-exception branch is the REASON the close is scoped by owned_runner — the
    # handled-failure tests would also pass with a close on the return path.
    run, suite, connection, checks = _graph(1)
    session = FakeSession(run=run, suite=suite, connection=connection, checks=checks)
    runner = ClosableFakeRunner(
        SuiteOutcome(success=True, checks=[CheckOutcome("x", success=True)])
    )
    monkeypatch.setattr(tasks, "build_check_runner", lambda **_kw: runner)

    def _boom(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("unexpected mid-run crash")

    monkeypatch.setattr(run_service, "execute_run", _boom)

    with pytest.raises(RuntimeError, match="unexpected mid-run crash"):
        tasks._run_suite(_sess(session), run_id=run.id)
    assert runner.closed == 1


def test_run_suite_tolerates_runner_without_close(monkeypatch: pytest.MonkeyPatch) -> None:
    # Flat-file / Iceberg runners have no close() — the lifecycle hook must no-op.
    run, suite, connection, checks = _graph(1)
    session = FakeSession(run=run, suite=suite, connection=connection, checks=checks)
    runner = FakeRunner(SuiteOutcome(success=True, checks=[CheckOutcome("x", success=True)]))
    monkeypatch.setattr(tasks, "build_check_runner", lambda **_kw: runner)

    assert tasks._run_suite(_sess(session), run_id=run.id) == "succeeded"


# ───────────────────────── task wrapper ────────────────────────────


def test_task_wrapper_opens_and_closes_session(monkeypatch: pytest.MonkeyPatch) -> None:
    run, suite, connection, checks = _graph(1)
    session = FakeSession(run=run, suite=suite, connection=connection, checks=checks)
    runner = FakeRunner(SuiteOutcome(success=True, checks=[CheckOutcome("x", success=True)]))
    monkeypatch.setattr(tasks, "get_session", lambda: session)
    monkeypatch.setattr(tasks, "build_check_runner", lambda **_kw: runner)

    status = tasks.run_suite(str(run.id))

    assert status == "succeeded"
    assert session.closed is True


def test_run_suite_brackets_run_with_lineage_hooks(monkeypatch: pytest.MonkeyPatch) -> None:
    # The task emits an OpenLineage START before the run and a terminal after it
    # (ADR 0034, #758) — both dark-by-default no-ops here, but the calls must fire.
    run, suite, connection, checks = _graph(1)
    session = FakeSession(run=run, suite=suite, connection=connection, checks=checks)
    runner = FakeRunner(SuiteOutcome(success=True, checks=[CheckOutcome("x", success=True)]))
    monkeypatch.setattr(tasks, "get_session", lambda: session)
    monkeypatch.setattr(tasks, "build_check_runner", lambda **_kw: runner)
    calls: list[str] = []
    monkeypatch.setattr(
        lineage_dispatch, "emit_run_lineage_start", lambda *_a, **_k: calls.append("start")
    )
    monkeypatch.setattr(
        lineage_dispatch, "emit_run_lineage_terminal", lambda *_a, **_k: calls.append("terminal")
    )

    assert tasks.run_suite(str(run.id)) == "succeeded"
    # START fires before the terminal (which fires after the run executed).
    assert calls == ["start", "terminal"]


def test_run_suite_crash_still_emits_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    # Review finding on #765: if _run_suite raises before driving the run to a terminal status.
    run, suite, connection, checks = _graph(1)
    session = FakeSession(run=run, suite=suite, connection=connection, checks=checks)
    monkeypatch.setattr(tasks, "get_session", lambda: session)
    calls: list[str] = []
    monkeypatch.setattr(
        lineage_dispatch, "emit_run_lineage_start", lambda *_a, **_k: calls.append("start")
    )
    monkeypatch.setattr(
        lineage_dispatch, "emit_run_lineage_terminal", lambda *_a, **_k: calls.append("terminal")
    )

    def _boom(*_a: object, **_k: object) -> str:
        raise RuntimeError("db hiccup before _run_suite's own handling engaged")

    monkeypatch.setattr(tasks, "_run_suite", _boom)

    with pytest.raises(RuntimeError, match="db hiccup"):
        tasks.run_suite(str(run.id))
    # The pair is intact even on the crash path, and the session still closed.
    assert calls == ["start", "terminal"]
    assert session.closed is True


def test_run_suite_drives_the_datasource_health_edges(monkeypatch: Any) -> None:
    """The run path must actually be WIRED to the health alert (#996)."""
    from backend.app.worker import tasks

    calls: list[str] = []
    session = FakeSession()
    monkeypatch.setattr(tasks, "get_session", lambda: _sess(session))
    monkeypatch.setattr(tasks, "_run_suite", lambda *_a, **_k: "succeeded")
    from backend.app.alerting import dispatch as alert_dispatch
    from backend.app.lineage import dispatch as lineage_dispatch
    from backend.app.services import incident_service

    monkeypatch.setattr(lineage_dispatch, "emit_run_lineage_start", lambda *_a, **_k: None)
    monkeypatch.setattr(lineage_dispatch, "emit_run_lineage_terminal", lambda *_a, **_k: None)
    monkeypatch.setattr(incident_service, "sync_incidents_for_run", lambda *_a, **_k: [])
    monkeypatch.setattr(
        alert_dispatch, "publish_run_outcome", lambda *_a, **_k: calls.append("outcome")
    )
    monkeypatch.setattr(
        tasks,
        "_alert_datasource_health_for_run",
        lambda *_a, **_k: calls.append("health"),
    )

    tasks.run_suite(str(uuid.uuid4()))

    assert "health" in calls, "run_suite must drive the datasource health edges"
    # After the outcome publish: the run's own report goes first, the connection -level edge second,
    # so an operator reads "this run failed" before "this connection looks dead".
    assert calls == ["outcome", "health"]


def test_run_suite_fires_suite_triggers_last_and_fail_soft(monkeypatch: Any) -> None:
    """ADR 0051: the followers are queued after every alert hook, and a broken trigger never
    fails the run that completed."""
    from backend.app.worker import tasks

    calls: list[str] = []
    session = FakeSession()
    monkeypatch.setattr(tasks, "get_session", lambda: _sess(session))
    monkeypatch.setattr(tasks, "_run_suite", lambda *_a, **_k: "succeeded")
    from backend.app.alerting import dispatch as alert_dispatch
    from backend.app.lineage import dispatch as lineage_dispatch
    from backend.app.services import incident_service, suite_trigger_service

    monkeypatch.setattr(lineage_dispatch, "emit_run_lineage_start", lambda *_a, **_k: None)
    monkeypatch.setattr(lineage_dispatch, "emit_run_lineage_terminal", lambda *_a, **_k: None)
    monkeypatch.setattr(incident_service, "sync_incidents_for_run", lambda *_a, **_k: [])
    monkeypatch.setattr(
        alert_dispatch, "publish_run_outcome", lambda *_a, **_k: calls.append("outcome")
    )
    monkeypatch.setattr(
        tasks, "_alert_datasource_health_for_run", lambda *_a, **_k: calls.append("health")
    )

    def _boom(*_a: Any, **_k: Any) -> None:
        calls.append("suite_triggers")
        raise RuntimeError("binding table on fire")

    monkeypatch.setattr(suite_trigger_service, "fire_for_run", _boom)

    assert tasks.run_suite(str(uuid.uuid4())) == "succeeded"
    assert calls == ["outcome", "health", "suite_triggers"]


def test_a_run_whose_credential_is_gone_from_the_store_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#3098: the real runner build against a store that no longer holds the secret."""
    from backend.app.services.failure_classifier import MISSING_CREDENTIAL_MESSAGE
    from backend.tests.support.fake_secret_store import FakeSecretStore

    run, suite, connection, checks = _graph(1)
    connection.type = "postgres"
    connection.config = {"host": "db.internal", "database": "warehouse", "user": "reader"}
    connection.secret_ref = "conn-postgres-warehouse-dev"
    run.queued_reason = "starting"
    session = FakeSession(run=run, suite=suite, connection=connection, checks=checks)
    monkeypatch.setattr(tasks, "get_secret_store", lambda: FakeSecretStore())

    assert tasks._run_suite(_sess(session), run_id=run.id) == "failed"
    assert run.failure_reason == MISSING_CREDENTIAL_MESSAGE
