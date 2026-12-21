"""The test-results importer (ADR 0057 §3 to §10), fed by a real dbt run with every outcome."""

from __future__ import annotations

import dataclasses
import json
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select, text

from backend.app.alerting import dispatch as alert_dispatch
from backend.app.db.models import (
    EXTERNAL_ENGINE,
    IMPORTED_KIND,
    IMPORTED_ORIGIN,
    PIPELINE_RUN_ID_MAX_LENGTH,
    Asset,
    Check,
    Connection,
    Incident,
    Notification,
    Result,
    Run,
    Suite,
    User,
)
from backend.app.orchestration.base import ExternalTestBatch
from backend.app.orchestration.dbt import DbtProvider
from backend.app.services import test_results_import as importer
from backend.app.services.asset_identity import resolve_asset_identity

_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
_INVOCATION = "a438bada-a5dd-4a98-ac5c-4c3513e03948"
_JOB = "nightly"
_DS_CONFIG = {"host": "wh.example.com", "database": "warehouse", "user": "reader"}
_REVENUE = "mart_order_revenue"
_CUSTOMERS = "mart_customer_orders"
_FAILING = "accepted_values_mart_order_revenue_line_count__1"
NOW = datetime(2026, 12, 12, 8, 0, tzinfo=UTC)


@dataclasses.dataclass(frozen=True)
class _Run:
    provider_run_id: str = _INVOCATION
    pipeline_or_dag_id: str = _JOB


def _real_batch(tmp_path: Path) -> ExternalTestBatch:
    latest = tmp_path / _JOB / "latest"
    latest.mkdir(parents=True)
    for name, fixture in (
        ("run_results.json", "dbt_run_results_v6_outcomes.json"),
        ("manifest.json", "dbt_manifest_v12_postgres.json"),
    ):
        (latest / name).write_bytes((_FIXTURES / fixture).read_bytes())
    config = {"project_name": "shop", "artifacts_uri": f"file://{tmp_path}", "jobs": [_JOB]}
    batch = DbtProvider().read_test_results(config, None, _Run())
    assert isinstance(batch, ExternalTestBatch)
    return batch


@dataclasses.dataclass
class _World:
    db: Any
    datasource: Connection
    dbt: Connection
    assets: dict[str, Asset]

    def table_asset(
        self, table: str, *, schema: str = "dq_fx", owner: Connection | None = None
    ) -> Asset:
        ident = resolve_asset_identity("postgres", _DS_CONFIG, {"schema": schema, "table": table})
        asset = Asset(
            namespace=ident.namespace,
            name=ident.name,
            env="dev",
            connection_id=(owner or self.datasource).id,
            first_seen=NOW,
            last_seen=NOW,
        )
        self.db.add(asset)
        self.db.commit()
        self.assets[table] = asset
        return asset

    def suite(self, table: str) -> Suite:
        suite: Suite | None = self.db.scalar(
            select(Suite).where(
                Suite.asset_id == self.assets[table].id, Suite.origin == IMPORTED_ORIGIN
            )
        )
        assert suite is not None
        return suite

    def checks(self, table: str) -> dict[str, Check]:
        rows = self.db.scalars(select(Check).where(Check.suite_id == self.suite(table).id))
        return {c.name: c for c in rows}

    def results(self, run_id: uuid.UUID) -> dict[str, Result]:
        rows = self.db.execute(
            select(Check.name, Result)
            .join(Result, Result.check_id == Check.id)
            .where(Result.run_id == run_id)
        ).all()
        return {str(name): result for name, result in rows}

    def count(self, model: Any) -> int:
        return int(self.db.scalar(select(func.count()).select_from(model)) or 0)


@pytest.fixture
def world(db_session: Any) -> _World:
    admin = User(aad_object_id=uuid.uuid4().hex, email=f"{uuid.uuid4().hex}@x.io", role="admin")
    db_session.add(admin)
    db_session.flush()
    datasource = Connection(
        name=f"pg-{uuid.uuid4().hex[:8]}",
        type="postgres",
        env="dev",
        config=dict(_DS_CONFIG),
        secret_ref="kv-pg",
        created_by=admin.id,
    )
    dbt = Connection(
        name=f"dbt-{uuid.uuid4().hex[:8]}",
        type="dbt",
        env="dev",
        config={"project_name": "shop", "artifacts_uri": "file:///dbt", "jobs": [_JOB]},
        secret_ref="kv-dbt",
        created_by=admin.id,
    )
    db_session.add_all([datasource, dbt])
    db_session.commit()
    w = _World(db=db_session, datasource=datasource, dbt=dbt, assets={})
    w.table_asset(_REVENUE)
    w.table_asset(_CUSTOMERS)
    # The lineage pull files a source it has never seen under the dbt connection itself.
    w.table_asset("orders_header", schema="retail", owner=dbt)
    return w


@pytest.fixture
def hooks(monkeypatch: pytest.MonkeyPatch) -> list[uuid.UUID]:
    published: list[uuid.UUID] = []

    def publish(_session: Any, *, run_id: uuid.UUID) -> bool:
        published.append(run_id)
        return True

    monkeypatch.setattr(alert_dispatch, "publish_run_outcome", publish)
    return published


def test_a_real_run_lands_on_its_assets_as_read_only_checks(
    world: _World, tmp_path: Path, hooks: list[uuid.UUID]
) -> None:
    report = importer.import_batch(world.db, connection=world.dbt, batch=_real_batch(tmp_path))

    assert report.imported == 10
    assert report.unmapped == {"no_datasource_connection": 1, "no_asset": 1}
    assert (report.suites_created, report.checks_created, report.over_cap) == (2, 10, 0)
    suite = world.suite(_REVENUE)
    assert (suite.origin, suite.created_by, suite.connection_id) == (
        IMPORTED_ORIGIN,
        None,
        world.datasource.id,
    )
    assert suite.target == {"schema": "dq_fx", "table": _REVENUE}
    checks = world.checks(_REVENUE)
    assert len(checks) == 7
    failing = checks[_FAILING]
    assert (failing.kind, failing.engine, failing.origin) == (
        IMPORTED_KIND,
        EXTERNAL_ENGINE,
        IMPORTED_ORIGIN,
    )
    assert (failing.expectation_type, failing.dimension) == ("accepted_values", "validity")
    assert failing.external_ref == {
        "provider": "dbt",
        "connection_id": str(world.dbt.id),
        "job": _JOB,
        "unique_id": (failing.external_ref or {})["unique_id"],
        "test_type": "accepted_values",
        "column": "line_count",
    }
    assert checks["assert_line_count_not_negative"].dimension is None  # singular: unclassified
    assert world.checks(_CUSTOMERS)[
        "relationships_mart_customer_orders_customer_id__customer_id__ref_stg_customers_"
    ].dimension == ("integrity")
    assert sorted(hooks) == sorted(report.run_ids)


def test_each_outcome_is_recorded_without_rows_or_text(
    world: _World, tmp_path: Path, hooks: Any
) -> None:
    report = importer.import_batch(world.db, connection=world.dbt, batch=_real_batch(tmp_path))
    run = world.db.scalar(select(Run).where(Run.suite_id == world.suite(_REVENUE).id))
    assert run is not None and run.id in report.run_ids
    assert run.triggered_by == f"import:dbt:{_JOB}:{_INVOCATION}"
    assert (run.status, run.recorded_worst_severity) == ("succeeded", "fail")
    # The errored test is a result but not a verdict, so it is not counted as a check.
    assert (run.recorded_results_total, run.recorded_checks_total) == (7, 6)
    assert run.started_at is not None and run.finished_at is not None
    assert run.started_at <= run.finished_at
    assert run.results_rolled_up_at is not None
    results = world.results(run.id)
    failed = results[_FAILING]
    assert (failed.status, failed.metric_value) == ("fail", Decimal(11))
    assert failed.observed_value == {"evaluated_by": "dbt", "failures": 11}
    assert failed.duration_ms is not None and failed.sample_failures is None
    assert (
        results["line_count_is_two_or_less"].status,
        results["line_count_is_two_or_less"].metric_value,
    ) == ("warn", Decimal(10))
    errored = results["assert_errors_at_run_time"]
    assert (errored.status, errored.metric_value) == ("error", None)
    assert errored.observed_value == {"evaluated_by": "dbt", "reason": "external_test_error"}
    assert "Database Error" not in json.dumps([r.observed_value for r in results.values()])


def test_a_failing_imported_test_opens_an_incident_on_its_asset(
    world: _World, tmp_path: Path, hooks: Any
) -> None:
    importer.import_batch(world.db, connection=world.dbt, batch=_real_batch(tmp_path))
    failing = world.checks(_REVENUE)[_FAILING]
    incident = world.db.scalar(select(Incident).where(Incident.check_id == failing.id))
    assert incident is not None
    assert (incident.asset_id, incident.status) == (world.assets[_REVENUE].id, "open")


def test_the_same_invocation_is_imported_once(world: _World, tmp_path: Path, hooks: Any) -> None:
    batch = _real_batch(tmp_path)
    importer.import_batch(world.db, connection=world.dbt, batch=batch)
    counts = (world.count(Suite), world.count(Check), world.count(Run), world.count(Result))

    again = importer.import_batch(world.db, connection=world.dbt, batch=batch)

    assert (again.imported, again.already_imported, again.run_ids) == (0, 10, [])
    assert (again.suites_created, again.checks_created) == (0, 0)
    assert (world.count(Suite), world.count(Check), world.count(Run), world.count(Result)) == counts


def test_a_later_invocation_reuses_the_suites_and_checks(
    world: _World, tmp_path: Path, hooks: Any
) -> None:
    batch = _real_batch(tmp_path)
    importer.import_batch(world.db, connection=world.dbt, batch=batch)
    later = importer.import_batch(
        world.db, connection=world.dbt, batch=dataclasses.replace(batch, provider_run_id="inv-2")
    )
    assert (later.imported, later.suites_created, later.checks_created) == (10, 0, 0)
    assert len(later.run_ids) == 2


def test_a_persons_dimension_and_switch_survive_the_next_import(
    world: _World, tmp_path: Path, hooks: Any
) -> None:
    batch = _real_batch(tmp_path)
    importer.import_batch(world.db, connection=world.dbt, batch=batch)
    checks = world.checks(_REVENUE)
    checks[_FAILING].dimension = "accuracy"
    checks["line_count_is_two_or_less"].enabled = False
    world.db.commit()

    later = importer.import_batch(
        world.db, connection=world.dbt, batch=dataclasses.replace(batch, provider_run_id="inv-2")
    )

    world.db.expire_all()
    checks = world.checks(_REVENUE)
    assert checks[_FAILING].dimension == "accuracy"
    assert checks["line_count_is_two_or_less"].enabled is False
    revenue_run = next(
        rid for rid in later.run_ids if world.db.get(Run, rid).suite_id == world.suite(_REVENUE).id
    )
    assert "line_count_is_two_or_less" not in world.results(revenue_run)  # off, so not recorded
    assert _FAILING in world.results(revenue_run)


def test_a_test_the_project_dropped_is_disabled_and_comes_back_when_restored(
    world: _World, tmp_path: Path, hooks: Any
) -> None:
    batch = _real_batch(tmp_path)
    importer.import_batch(world.db, connection=world.dbt, batch=batch)
    dropped = world.checks(_REVENUE)[_FAILING]
    dropped_id = (dropped.external_ref or {})["unique_id"]
    world.checks(_REVENUE)["line_count_is_two_or_less"].enabled = False  # a person's choice
    world.db.commit()

    without = dataclasses.replace(
        batch,
        provider_run_id="inv-2",
        results=tuple(r for r in batch.results if r.unique_id != dropped_id),
        known_tests=batch.known_tests - {dropped_id},
    )
    report = importer.import_batch(world.db, connection=world.dbt, batch=without)
    world.db.expire_all()
    assert report.checks_disabled == 1
    assert world.checks(_REVENUE)[_FAILING].enabled is False
    assert (world.checks(_REVENUE)[_FAILING].external_ref or {})["removed"] is True
    assert world.count(Result) > 0  # its history stays

    importer.import_batch(
        world.db, connection=world.dbt, batch=dataclasses.replace(batch, provider_run_id="inv-3")
    )
    world.db.expire_all()
    checks = world.checks(_REVENUE)
    assert checks[_FAILING].enabled is True
    assert checks["line_count_is_two_or_less"].enabled is False  # never the import's to undo


def test_a_test_merely_not_selected_stays_enabled(
    world: _World, tmp_path: Path, hooks: Any
) -> None:
    batch = _real_batch(tmp_path)
    importer.import_batch(world.db, connection=world.dbt, batch=batch)
    selected = dataclasses.replace(
        batch,
        provider_run_id="inv-2",
        results=tuple(r for r in batch.results if r.name == _FAILING),
    )
    report = importer.import_batch(world.db, connection=world.dbt, batch=selected)
    world.db.expire_all()
    assert report.checks_disabled == 0
    assert all(c.enabled for c in world.checks(_REVENUE).values())


def test_no_known_tests_disables_nothing(world: _World, tmp_path: Path, hooks: Any) -> None:
    batch = _real_batch(tmp_path)
    importer.import_batch(world.db, connection=world.dbt, batch=batch)
    silent = dataclasses.replace(batch, provider_run_id="inv-2", known_tests=frozenset())
    assert importer.import_batch(world.db, connection=world.dbt, batch=silent).checks_disabled == 0


def test_tests_that_cannot_be_placed_are_counted_by_reason(
    world: _World, tmp_path: Path, hooks: Any
) -> None:
    batch = _real_batch(tmp_path)
    by_name = {r.name: r for r in batch.results}
    revenue_node = by_name[_FAILING].attached_to
    unplaced = dataclasses.replace(
        batch,
        results=(
            dataclasses.replace(by_name[_FAILING], unique_id="test.a", attached_to=None),
            dataclasses.replace(by_name[_FAILING], unique_id="test.b", attached_to="model.p.eph"),
            dataclasses.replace(by_name[_FAILING], unique_id="test.c", attached_to="test.p.x"),
            dataclasses.replace(by_name[_FAILING], unique_id="test.d", attached_to=revenue_node),
        ),
        virtual_nodes=frozenset({"model.p.eph"}),
    )
    report = importer.import_batch(world.db, connection=world.dbt, batch=unplaced)
    assert report.unmapped == {"no_attachment": 1, "unknown_node": 1, "ephemeral": 1}
    assert report.imported == 1


def test_a_table_whose_name_does_not_round_trip_has_no_target(
    world: _World, tmp_path: Path, hooks: Any
) -> None:
    asset = world.assets[_REVENUE]
    asset.name = asset.name.upper()  # a quoted mixed-case name the target cannot express
    world.db.commit()
    batch = _real_batch(tmp_path)
    node = next(r.attached_to for r in batch.results if r.name == _FAILING)
    assert node is not None
    ident = batch.datasets[node]
    batch = dataclasses.replace(
        batch,
        datasets={
            **batch.datasets,
            node: dataclasses.replace(
                ident,
                database=ident.database.upper(),
                schema=ident.schema.upper(),
                name=ident.name.upper(),
            ),
        },
    )
    report = importer.import_batch(world.db, connection=world.dbt, batch=batch)
    assert report.unmapped["no_target"] == 7


def test_no_namespace_anchor_imports_nothing(world: _World, tmp_path: Path, hooks: Any) -> None:
    world.dbt.env = "prod"  # no asset of this project is filed under the dbt connection's env
    world.db.commit()
    report = importer.import_batch(world.db, connection=world.dbt, batch=_real_batch(tmp_path))
    assert report.imported == 0
    assert report.unmapped["no_namespace"] == 12
    assert world.count(Run) == 0


def test_a_pinned_namespace_is_used(world: _World, tmp_path: Path, hooks: Any) -> None:
    world.dbt.env = "prod"
    world.dbt.config = {**world.dbt.config, "lineage_namespace": world.assets[_REVENUE].namespace}
    world.db.commit()
    report = importer.import_batch(world.db, connection=world.dbt, batch=_real_batch(tmp_path))
    assert report.imported == 10


def test_the_cap_is_reported_not_silent(
    world: _World, tmp_path: Path, hooks: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(importer, "MAX_IMPORTED_TESTS", 5)
    report = importer.import_batch(world.db, connection=world.dbt, batch=_real_batch(tmp_path))
    assert report.over_cap == 7
    assert report.imported + sum(report.unmapped.values()) == 5


def test_the_report_is_json(world: _World, tmp_path: Path, hooks: Any) -> None:
    report = importer.import_batch(world.db, connection=world.dbt, batch=_real_batch(tmp_path))
    stored = json.loads(json.dumps(report.as_dict()))
    assert stored["imported"] == 10
    assert stored["unmapped"] == {"no_asset": 1, "no_datasource_connection": 1}
    assert len(stored["runs"]) == 2


def test_a_dimension_outside_the_vocabulary_is_unclassified(
    world: _World, tmp_path: Path, hooks: Any
) -> None:
    batch = _real_batch(tmp_path)
    batch = dataclasses.replace(
        batch,
        results=tuple(
            dataclasses.replace(r, dimension="freshness") if r.name == _FAILING else r
            for r in batch.results
        ),
    )
    importer.import_batch(world.db, connection=world.dbt, batch=batch)
    assert world.checks(_REVENUE)[_FAILING].dimension is None


@pytest.mark.parametrize(
    ("status", "failures", "expected", "metric", "observed"),
    [
        ("pass", 0, "pass", 0, {"evaluated_by": "dbt", "failures": 0}),
        ("warn", 4, "warn", 4, {"evaluated_by": "dbt", "failures": 4}),
        ("fail", 9, "fail", 9, {"evaluated_by": "dbt", "failures": 9}),
        ("error", None, "error", None, {"evaluated_by": "dbt", "reason": "external_test_error"}),
        ("skipped", None, "skip", None, {"evaluated_by": "dbt", "reason": "external_test_skipped"}),
        (
            "a-new-word",
            None,
            "error",
            None,
            {"evaluated_by": "dbt", "reason": "external_test_error"},
        ),
    ],
)
def test_each_status_becomes_a_result(
    tmp_path: Path, status: str, failures: Any, expected: str, metric: Any, observed: Any
) -> None:
    template = next(r for r in _real_batch(tmp_path).results if r.name == _FAILING)
    result = dataclasses.replace(template, status=status, failures=failures, execution_time_s=0.25)
    row = importer._result_row(uuid.uuid4(), uuid.uuid4(), result, provider="dbt")
    assert (row["status"], row["metric_value"], row["observed_value"]) == (
        expected,
        metric,
        observed,
    )
    assert row["duration_ms"] == 250


def test_one_jobs_project_does_not_disable_anothers_tests(
    world: _World, tmp_path: Path, hooks: Any
) -> None:
    """Two jobs on one connection can build different projects; each sweeps only its own."""
    batch = _real_batch(tmp_path)
    importer.import_batch(world.db, connection=world.dbt, batch=batch)
    only = next(r for r in batch.results if r.name == _FAILING)
    other_job = dataclasses.replace(
        batch,
        pipeline_or_dag_id="hourly",
        provider_run_id="inv-hourly",
        results=(only,),
        known_tests=frozenset({only.unique_id}),
    )
    report = importer.import_batch(world.db, connection=world.dbt, batch=other_job)
    world.db.expire_all()
    assert report.checks_disabled == 0
    assert all(c.enabled for c in world.checks(_REVENUE).values())


def _with(batch: ExternalTestBatch, **changes_by_name: dict[str, Any]) -> ExternalTestBatch:
    return dataclasses.replace(
        batch,
        results=tuple(
            dataclasses.replace(r, **changes_by_name[r.name]) if r.name in changes_by_name else r
            for r in batch.results
        ),
    )


_CUSTOMERS_NOT_NULL = "not_null_mart_customer_orders_customer_id"


def test_a_test_sent_twice_is_imported_once(world: _World, tmp_path: Path, hooks: Any) -> None:
    batch = _real_batch(tmp_path)
    doubled = dataclasses.replace(batch, results=batch.results + batch.results[:3])
    report = importer.import_batch(world.db, connection=world.dbt, batch=doubled)
    assert (report.duplicates, report.imported, report.failed) == (3, 10, 0)


def test_one_suites_failure_keeps_the_others_and_their_incidents(
    world: _World, tmp_path: Path, hooks: list[uuid.UUID], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A suite that fails is counted; the ones that committed still run their hooks."""
    customers = world.assets[_CUSTOMERS].id
    real = importer._write_run

    def failing_for_customers(session: Any, suite: Suite, *args: Any, **kwargs: Any) -> Any:
        if suite.asset_id == customers:
            raise RuntimeError("the database went away")
        return real(session, suite, *args, **kwargs)

    monkeypatch.setattr(importer, "_write_run", failing_for_customers)
    report = importer.import_batch(world.db, connection=world.dbt, batch=_real_batch(tmp_path))

    assert (report.imported, report.failed) == (7, 3)
    assert len(report.run_ids) == 1 and hooks == report.run_ids
    failing = world.checks(_REVENUE)[_FAILING]
    assert world.db.scalar(select(Incident).where(Incident.check_id == failing.id)) is not None
    assert world.db.scalar(select(Suite).where(Suite.asset_id == customers)) is None


def test_a_hook_that_breaks_its_transaction_does_not_break_the_next_run(
    world: _World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The alert publisher logs and swallows its error without rolling back."""

    def broken_publish(session: Any, *, run_id: uuid.UUID) -> bool:
        try:
            session.execute(text("SELECT 1 / 0"))
        except Exception:
            return False
        return True

    monkeypatch.setattr(alert_dispatch, "publish_run_outcome", broken_publish)
    owner = User(aad_object_id=uuid.uuid4().hex, email=f"{uuid.uuid4().hex}@x.io")
    world.db.add(owner)
    world.db.flush()
    world.assets[_CUSTOMERS].owner_user_id = owner.id
    world.db.commit()
    batch = _real_batch(tmp_path)
    # The first suite opens no incident, so nothing after its broken publish rolls back.
    passing = {r.name: {"status": "pass", "failures": 0} for r in batch.results}
    batch = _with(batch, **{**passing, _CUSTOMERS_NOT_NULL: {"status": "fail", "failures": 2}})
    assert batch.results[0].attached_to != batch.results[-1].attached_to
    importer.import_batch(world.db, connection=world.dbt, batch=batch)
    incident = world.db.scalar(
        select(Incident).where(
            Incident.check_id == world.checks(_CUSTOMERS)[_CUSTOMERS_NOT_NULL].id
        )
    )
    assert incident is not None
    told = world.db.scalars(
        select(Notification.user_id).where(Notification.incident_id == incident.id)
    ).all()
    assert owner.id in told


def test_another_connections_job_of_the_same_name_disables_nothing_here(
    world: _World, tmp_path: Path, hooks: Any
) -> None:
    batch = _real_batch(tmp_path)
    importer.import_batch(world.db, connection=world.dbt, batch=batch)
    other = Connection(
        name=f"dbt-{uuid.uuid4().hex[:8]}",
        type="dbt",
        env="dev",
        config={**world.dbt.config, "project_name": "billing"},
        secret_ref="kv-dbt-2",
        created_by=world.datasource.created_by,
    )
    world.db.add(other)
    world.db.commit()
    unrelated = dataclasses.replace(
        batch, provider_run_id="inv-b", results=(), known_tests=frozenset({"test.other.x"})
    )
    report = importer.import_batch(world.db, connection=other, batch=unrelated)
    world.db.expire_all()
    assert report.checks_disabled == 0
    assert all(c.enabled for c in world.checks(_REVENUE).values())


def test_a_check_a_person_switched_off_stays_off_through_removal_and_return(
    world: _World, tmp_path: Path, hooks: Any
) -> None:
    batch = _real_batch(tmp_path)
    importer.import_batch(world.db, connection=world.dbt, batch=batch)
    check = world.checks(_REVENUE)[_FAILING]
    check.enabled = False
    world.db.commit()
    gone = (check.external_ref or {})["unique_id"]
    removed = dataclasses.replace(
        batch,
        provider_run_id="inv-2",
        results=tuple(r for r in batch.results if r.unique_id != gone),
        known_tests=batch.known_tests - {gone},
    )
    assert importer.import_batch(world.db, connection=world.dbt, batch=removed).checks_disabled == 0
    importer.import_batch(
        world.db, connection=world.dbt, batch=dataclasses.replace(batch, provider_run_id="inv-3")
    )
    world.db.expire_all()
    assert world.checks(_REVENUE)[_FAILING].enabled is False


def test_a_suite_whose_checks_are_all_off_writes_no_run(
    world: _World, tmp_path: Path, hooks: list[uuid.UUID]
) -> None:
    batch = _real_batch(tmp_path)
    importer.import_batch(world.db, connection=world.dbt, batch=batch)
    for check in world.checks(_CUSTOMERS).values():
        check.enabled = False
    world.db.commit()
    hooks.clear()
    report = importer.import_batch(
        world.db, connection=world.dbt, batch=dataclasses.replace(batch, provider_run_id="inv-2")
    )
    assert (report.imported, report.not_recorded_disabled) == (7, 3)
    customers_suite = world.suite(_CUSTOMERS).id
    assert not world.db.scalar(
        select(func.count())
        .select_from(Run)
        .where(Run.suite_id == customers_suite, Run.triggered_by.like("%inv-2"))
    )
    assert len(hooks) == 1


def test_a_test_whose_model_moved_leaves_no_stale_check_behind(
    world: _World, tmp_path: Path, hooks: Any
) -> None:
    batch = _real_batch(tmp_path)
    importer.import_batch(world.db, connection=world.dbt, batch=batch)
    customers_node = next(r.attached_to for r in batch.results if r.name == _CUSTOMERS_NOT_NULL)
    moved = _with(
        dataclasses.replace(batch, provider_run_id="inv-2"),
        **{_FAILING: {"attached_to": customers_node}},
    )
    report = importer.import_batch(world.db, connection=world.dbt, batch=moved)
    world.db.expire_all()
    assert report.checks_disabled == 1
    assert world.checks(_REVENUE)[_FAILING].enabled is False
    assert world.checks(_CUSTOMERS)[_FAILING].enabled is True


def test_a_replay_changes_no_check(world: _World, tmp_path: Path, hooks: Any) -> None:
    batch = _real_batch(tmp_path)
    importer.import_batch(world.db, connection=world.dbt, batch=batch)
    check = world.checks(_REVENUE)[_FAILING]
    check.enabled = False
    check.external_ref = {**(check.external_ref or {}), "removed": True}
    world.db.commit()
    importer.import_batch(world.db, connection=world.dbt, batch=batch)
    world.db.expire_all()
    assert world.checks(_REVENUE)[_FAILING].enabled is False


def test_only_an_orchestration_connection_imports(world: _World, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="not an orchestration connection"):
        importer.import_batch(world.db, connection=world.datasource, batch=_real_batch(tmp_path))


def test_the_provider_name_comes_from_the_connection(
    world: _World, tmp_path: Path, hooks: Any
) -> None:
    world.dbt.type = "airflow"
    world.db.commit()
    report = importer.import_batch(world.db, connection=world.dbt, batch=_real_batch(tmp_path))
    run = world.db.get(Run, report.run_ids[0])
    assert run is not None and (run.triggered_by or "").startswith("import:airflow:")
    check = world.checks(_REVENUE)[_FAILING]
    assert (check.external_ref or {})["provider"] == "airflow"
    assert world.suite(_REVENUE).name.startswith("airflow tests: ")


def test_a_run_with_no_times_is_still_dated(world: _World, tmp_path: Path, hooks: Any) -> None:
    batch = _real_batch(tmp_path)
    undated = dataclasses.replace(
        batch,
        generated_at=None,
        results=tuple(
            dataclasses.replace(r, started_at=None, completed_at=None) for r in batch.results
        ),
    )
    report = importer.import_batch(world.db, connection=world.dbt, batch=undated)
    run = world.db.get(Run, report.run_ids[0])
    assert run is not None and run.started_at is not None and run.finished_at is not None


def test_an_import_with_the_longest_ids_writes_its_runs(
    world: _World, tmp_path: Path, hooks: Any
) -> None:
    long_job, long_run = "j" * PIPELINE_RUN_ID_MAX_LENGTH, "i" * PIPELINE_RUN_ID_MAX_LENGTH
    batch = dataclasses.replace(
        _real_batch(tmp_path), pipeline_or_dag_id=long_job, provider_run_id=long_run
    )
    report = importer.import_batch(world.db, connection=world.dbt, batch=batch)
    assert report.run_ids
    markers = set(world.db.scalars(select(Run.triggered_by).where(Run.id.in_(report.run_ids))))
    assert markers == {f"import:dbt:{long_job}:{long_run}"}
