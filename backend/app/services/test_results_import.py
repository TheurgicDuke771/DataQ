"""Import tests an orchestration provider already ran as read-only results (ADR 0057).

Each test is placed on the asset its provider node names, in that asset's one imported suite,
as one imported check; each invocation writes one import run per suite. Nothing here runs a
query against a datasource, and nothing here names a provider: the batch is provider-neutral.
"""

from __future__ import annotations

import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import case, func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from backend.app.alerting import dispatch as alert_dispatch
from backend.app.core.logging import get_logger
from backend.app.db.literals import sql_constant
from backend.app.db.models import (
    DQ_DIMENSIONS,
    EXTERNAL_ENGINE,
    IMPORT_RUN_PREFIX,
    IMPORTED_KIND,
    IMPORTED_ORIGIN,
    ORCHESTRATION_PROVIDERS,
    RUN_DEDUP_PREDICATE,
    Asset,
    Check,
    Connection,
    Result,
    Run,
    Suite,
)
from backend.app.lineage.edges import _canonical_name, _resolve_namespace
from backend.app.orchestration.base import ExternalTestBatch, ExternalTestResult
from backend.app.services import incident_service, owner_routing, result_rollup
from backend.app.services.coverage_service import target_for_asset
from backend.app.services.run_service import recorded_outcome_values

log = get_logger(__name__)

#: Tests imported per invocation, across all its suites (ADR 0057 §10); the rest are reported.
MAX_IMPORTED_TESTS = 20_000

#: Why a test was not imported (ADR 0057 §3). A test is never placed on a guessed asset.
UNMAPPED_REASONS = (
    "no_attachment",
    "ephemeral",
    "no_namespace",
    "no_asset",
    "no_datasource_connection",
    "no_target",
)

#: A provider's test outcome as a DataQ result status (ADR 0057 §7): its own severity stands,
#: and ``error`` / ``skipped`` are operational statuses with no health weight.
_RESULT_STATUS = {
    "pass": "pass",  # nosec B105 - a test outcome, not a credential
    "warn": "warn",
    "fail": "fail",
    "error": "error",
    "skipped": "skip",
}

#: The dimension a test type measures (ADR 0057 §8). Anything else stays unclassified.
TEST_TYPE_DIMENSIONS: dict[str, str] = {
    "not_null": "completeness",
    "unique": "uniqueness",
    "accepted_values": "validity",
    "relationships": "integrity",
    "dbt_utils.not_null_proportion": "completeness",
    "dbt_utils.not_empty_string": "completeness",
    "dbt_utils.at_least_one": "completeness",
    "dbt_utils.unique_combination_of_columns": "uniqueness",
    "dbt_utils.accepted_range": "validity",
    "dbt_utils.expression_is_true": "validity",
    "dbt_utils.not_constant": "validity",
    "dbt_utils.relationships_where": "integrity",
    "dbt_utils.recency": "timeliness",
    "dbt_utils.sequential_values": "consistency",
    "dbt_utils.equal_rowcount": "consistency",
    "dbt_utils.fewer_rows_than": "consistency",
    "dbt_utils.cardinality_equality": "consistency",
    "dbt_expectations.expect_column_values_to_not_be_null": "completeness",
    "dbt_expectations.expect_column_values_to_be_unique": "uniqueness",
    "dbt_expectations.expect_compound_columns_to_be_unique": "uniqueness",
    "dbt_expectations.expect_column_values_to_be_in_set": "validity",
    "dbt_expectations.expect_column_values_to_be_between": "validity",
    "dbt_expectations.expect_column_values_to_match_regex": "validity",
    "dbt_expectations.expect_row_values_to_have_recent_data": "timeliness",
    "dbt_expectations.expect_table_row_count_to_equal_other_table": "consistency",
}

_CHECK_NAME_MAX = 256
_TYPE_MAX = 128
_SUITE_NAME_MAX = 128
_UNIQUE_ID = text("(external_ref ->> 'unique_id')")


@dataclass
class ImportReport:
    """What one invocation's import did, as stored on the pipeline run."""

    imported: int = 0
    unmapped: Counter[str] = field(default_factory=Counter)
    over_cap: int = 0
    suites_created: int = 0
    checks_created: int = 0
    checks_disabled: int = 0
    already_imported: int = 0
    run_ids: list[uuid.UUID] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "imported": self.imported,
            "unmapped": dict(sorted(self.unmapped.items())),
            "over_cap": self.over_cap,
            "suites_created": self.suites_created,
            "checks_created": self.checks_created,
            "checks_disabled": self.checks_disabled,
            "already_imported": self.already_imported,
            "runs": [str(rid) for rid in self.run_ids],
        }


@dataclass(frozen=True)
class _Placement:
    asset: Asset
    datasource: Connection
    target: dict[str, str]


def import_batch(
    session: Session, *, connection: Connection, batch: ExternalTestBatch
) -> ImportReport:
    """Import ``batch``, read through the orchestration ``connection``, and return the report.

    Commits once per suite. A repeated call for the same invocation writes no second run.
    """
    provider = connection.type
    report = ImportReport()
    results = batch.results[:MAX_IMPORTED_TESTS]
    report.over_cap = len(batch.results) - len(results)
    if report.over_cap:
        log.warning(
            "test_results_import_over_cap", over_cap=report.over_cap, cap=MAX_IMPORTED_TESTS
        )

    placements = _place(session, connection=connection, batch=batch, results=results, report=report)
    by_asset: dict[uuid.UUID, list[ExternalTestResult]] = defaultdict(list)
    for result in results:
        placement = placements.get(result.unique_id)
        if placement is not None:
            by_asset[placement.asset.id].append(result)

    marker = f"{IMPORT_RUN_PREFIX}:{provider}:{batch.pipeline_or_dag_id}:{batch.provider_run_id}"
    for asset_results in by_asset.values():
        placement = placements[asset_results[0].unique_id]
        suite = _imported_suite(session, placement, provider=provider, report=report)
        check_ids = _upsert_checks(
            session,
            suite,
            asset_results,
            provider=provider,
            job=batch.pipeline_or_dag_id,
            report=report,
        )
        run_id = _write_run(session, suite, asset_results, check_ids, marker=marker, batch=batch)
        session.commit()
        if run_id is None:
            report.already_imported += len(asset_results)
            continue
        report.imported += len(asset_results)
        report.run_ids.append(run_id)

    report.checks_disabled = _disable_removed(
        session, provider=provider, job=batch.pipeline_or_dag_id, known=batch.known_tests
    )
    session.commit()
    for run_id in report.run_ids:
        _after_run(session, run_id)
    log.info("test_results_imported", provider=provider, **report.as_dict())
    return report


def _place(
    session: Session,
    *,
    connection: Connection,
    batch: ExternalTestBatch,
    results: tuple[ExternalTestResult, ...],
    report: ImportReport,
) -> dict[str, _Placement]:
    """Each placeable test's asset, suite connection and target; the rest counted by reason."""
    names: dict[str, str] = {}
    for result in results:
        node = result.attached_to
        if node is None:
            report.unmapped["no_attachment"] += 1
        elif node in batch.virtual_nodes:
            report.unmapped["ephemeral"] += 1
        elif node not in batch.datasets:
            report.unmapped["no_attachment"] += 1
        else:
            name = _canonical_name(batch.adapter_type, batch.datasets[node])
            if name:
                names[result.unique_id] = name
            else:
                report.unmapped["no_attachment"] += 1
    if not names:
        return {}
    namespace = _resolve_namespace(
        session, connection=connection, names=sorted(set(names.values()))
    )
    if namespace is None:
        report.unmapped["no_namespace"] += len(names)
        return {}

    assets = {
        a.name: a
        for a in session.scalars(
            select(Asset).where(Asset.namespace == namespace, Asset.name.in_(set(names.values())))
        )
    }
    connection_ids = {a.connection_id for a in assets.values() if a.connection_id is not None}
    datasources = {
        c.id: c
        for c in session.scalars(select(Connection).where(Connection.id.in_(connection_ids)))
        if c.type not in ORCHESTRATION_PROVIDERS
    }
    by_asset: dict[uuid.UUID, _Placement | str] = {}
    placements: dict[str, _Placement] = {}
    for unique_id, name in names.items():
        asset = assets.get(name)
        if asset is None:
            report.unmapped["no_asset"] += 1
            continue
        if asset.id not in by_asset:
            by_asset[asset.id] = _placement(asset, datasources)
        placement = by_asset[asset.id]
        if isinstance(placement, str):
            report.unmapped[placement] += 1
        else:
            placements[unique_id] = placement
    return placements


def _placement(asset: Asset, datasources: dict[uuid.UUID, Connection]) -> _Placement | str:
    datasource = datasources.get(asset.connection_id) if asset.connection_id else None
    if datasource is None:
        return "no_datasource_connection"
    target = target_for_asset(datasource, asset)
    if target is None:
        return "no_target"
    return _Placement(asset=asset, datasource=datasource, target=target)


def _imported_suite(
    session: Session, placement: _Placement, *, provider: str, report: ImportReport
) -> Suite:
    """The asset's one imported suite, created with no owner when it has none (ADR 0057 §4)."""
    created = session.execute(
        pg_insert(Suite)
        .values(
            id=uuid.uuid4(),
            name=f"{provider} tests: {placement.asset.name}"[:_SUITE_NAME_MAX],
            description=f"Results of the tests {provider} ran on this table, imported read-only.",
            connection_id=placement.datasource.id,
            target=placement.target,
            asset_id=placement.asset.id,
            origin=IMPORTED_ORIGIN,
            created_by=None,
        )
        .on_conflict_do_nothing(
            index_elements=[Suite.asset_id], index_where=text("origin = 'imported'")
        )
        .returning(Suite.id)
    ).scalar_one_or_none()
    if created is not None:
        report.suites_created += 1
    suite = session.scalar(
        select(Suite).where(Suite.asset_id == placement.asset.id, Suite.origin == IMPORTED_ORIGIN)
    )
    assert suite is not None  # nosec B101 - inserted or already present in this transaction
    return suite


def _upsert_checks(
    session: Session,
    suite: Suite,
    results: list[ExternalTestResult],
    *,
    provider: str,
    job: str,
    report: ImportReport,
) -> dict[str, uuid.UUID]:
    """One check per test, keyed by its ``unique_id``; a person's dimension, tags and switch are
    kept, and a test that comes back after being removed is enabled again."""
    rows = [
        {
            "id": uuid.uuid4(),
            "suite_id": suite.id,
            "name": result.name[:_CHECK_NAME_MAX],
            "kind": IMPORTED_KIND,
            "engine": EXTERNAL_ENGINE,
            "origin": IMPORTED_ORIGIN,
            "expectation_type": result.test_type[:_TYPE_MAX],
            "dimension": _dimension(result.test_type),
            "config": {},
            "enabled": True,
            "external_ref": {
                "provider": provider,
                "job": job,
                "unique_id": result.unique_id,
                "test_type": result.test_type,
                "column": result.column,
            },
        }
        for result in results
    ]
    statement = pg_insert(Check).values(rows)
    excluded = statement.excluded
    returned = session.execute(
        statement.on_conflict_do_update(
            index_elements=[Check.suite_id, _UNIQUE_ID],
            index_where=text("external_ref IS NOT NULL"),
            set_={
                "name": excluded.name,
                "expectation_type": excluded.expectation_type,
                "external_ref": excluded.external_ref,
                "enabled": case(
                    (Check.external_ref["removed"].astext == sql_constant("true"), True),
                    else_=Check.enabled,
                ),
                "updated_at": func.now(),
            },
        ).returning(Check.id, Check.external_ref["unique_id"].astext, text("xmax = 0"))
    ).all()
    report.checks_created += sum(1 for _, _, inserted in returned if inserted)
    return {unique_id: check_id for check_id, unique_id, _ in returned}


def _dimension(test_type: str) -> str | None:
    dimension = TEST_TYPE_DIMENSIONS.get(test_type)
    return dimension if dimension in DQ_DIMENSIONS else None


def _write_run(
    session: Session,
    suite: Suite,
    results: list[ExternalTestResult],
    check_ids: dict[str, uuid.UUID],
    *,
    marker: str,
    batch: ExternalTestBatch,
) -> uuid.UUID | None:
    """The suite's import run with its already-final results; None when this invocation was
    imported before. A disabled check's result is left out, as the run path leaves it out."""
    enabled = set(
        session.scalars(
            select(Check.id).where(Check.id.in_(check_ids.values()), Check.enabled.is_(True))
        )
    )
    started = [r.started_at for r in results if r.started_at is not None]
    finished = [r.completed_at for r in results if r.completed_at is not None]
    run_id = session.execute(
        pg_insert(Run)
        .values(
            id=uuid.uuid4(),
            suite_id=suite.id,
            asset_id=suite.asset_id,
            status="running",
            triggered_by=marker,
            started_at=min(started, default=batch.generated_at),
        )
        .on_conflict_do_nothing(
            index_elements=[Run.suite_id, Run.triggered_by],
            index_where=text(RUN_DEDUP_PREDICATE),
        )
        .returning(Run.id)
    ).scalar_one_or_none()
    if run_id is None:
        return None
    rows = [
        _result_row(run_id, check_ids[r.unique_id], r, provider=marker.split(":")[1])
        for r in results
        if check_ids.get(r.unique_id) in enabled
    ]
    if rows:
        session.execute(pg_insert(Result).values(rows))
    finished_at: datetime | None = max(finished, default=batch.generated_at)
    session.execute(
        update(Run)
        .where(Run.id == run_id)
        .values(
            status="succeeded",
            finished_at=finished_at,
            **recorded_outcome_values(session, run_id),
        )
    )
    result_rollup.roll_up_run(session, run_id)
    return run_id


def _result_row(
    run_id: uuid.UUID, check_id: uuid.UUID, result: ExternalTestResult, *, provider: str
) -> dict[str, Any]:
    """dbt's count of failing rows is the metric; no row, message or SQL is stored (§7)."""
    status = _RESULT_STATUS.get(result.status, "error")
    observed: dict[str, Any] = {"evaluated_by": provider}
    if status == "error":
        observed["reason"] = "external_test_error"
    elif status == "skip":
        observed["reason"] = "external_test_skipped"
    else:
        observed["failures"] = result.failures
    return {
        "id": uuid.uuid4(),
        "run_id": run_id,
        "check_id": check_id,
        "status": status,
        "metric_value": None if result.failures is None else Decimal(result.failures),
        "duration_ms": (
            None if result.execution_time_s is None else round(result.execution_time_s * 1000)
        ),
        "observed_value": observed,
    }


def _disable_removed(session: Session, *, provider: str, job: str, known: frozenset[str]) -> int:
    """Disable, never delete, the imported checks whose test the project no longer defines, so
    their history stays (ADR 0057 §4). With no known tests nothing is disabled: an empty set
    means the provider did not say, not that every test was removed."""
    if not known:
        return 0
    unique_id = Check.external_ref["unique_id"].astext
    disabled = session.execute(
        update(Check)
        .where(
            Check.origin == IMPORTED_ORIGIN,
            Check.external_ref["provider"].astext == sql_constant(provider),
            Check.external_ref["job"].astext == job,
            unique_id.not_in(sorted(known)),
            func.coalesce(Check.external_ref["removed"].astext, "false") != sql_constant("true"),
        )
        .values(
            enabled=False,
            external_ref=Check.external_ref.op("||")(text("""'{"removed": true}'::jsonb""")),
            updated_at=func.now(),
        )
        .execution_options(synchronize_session=False)
    )
    return int(getattr(disabled, "rowcount", 0) or 0)


def _after_run(session: Session, run_id: uuid.UUID) -> None:
    """The hooks a finished run calls: incidents first, so the alert can cite one, then the
    alert and the owners' notifications. Each never raises (ADR 0057 §9)."""
    opened = incident_service.sync_incidents_for_run(session, run_id=run_id)
    alert_dispatch.publish_run_outcome(session, run_id=run_id)
    owner_routing.route_opened_incidents(session, opened)
