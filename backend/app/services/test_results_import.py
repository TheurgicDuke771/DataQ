"""Import tests an orchestration provider already ran as read-only results (ADR 0057).

Each test is placed on the asset its provider node names, in that asset's one imported suite,
as one imported check; each invocation writes one import run per suite. Nothing here runs a
query against a datasource, and nothing here names a provider: the batch is provider-neutral.
"""

from __future__ import annotations

import uuid
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from pydantic import ValidationError
from sqlalchemy import case, func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from backend.app.alerting import dispatch as alert_dispatch
from backend.app.core.logging import get_logger
from backend.app.core.secrets import SecretStore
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
    PipelineRun,
    Result,
    Run,
    Suite,
)
from backend.app.lineage.edges import canonical_name, resolve_namespace
from backend.app.orchestration.base import (
    ExternalTestBatch,
    ExternalTestResult,
    ExternalTestsUnavailable,
)
from backend.app.orchestration.registry import UnsupportedProviderError, get_orchestration_provider
from backend.app.services import incident_service, owner_routing, result_rollup
from backend.app.services.coverage_service import target_for_asset
from backend.app.services.run_service import recorded_outcome_values

log = get_logger(__name__)

#: How long a run's artefacts may take to arrive before the miss is final (ADR 0057 §1).
PENDING_WINDOW = timedelta(hours=24)
# How long a run whose `latest/` holds a newer build's artefacts is still re-read: an
# overlapping older build may upload its own after the newer one.
SUPERSEDED_GRACE = timedelta(hours=1)
#: Outcomes a later attempt never changes.
FINAL_STATUSES = frozenset({"imported", "partial", "unavailable", "failed"})
#: Pending runs retried per sweep, oldest first.
RETRY_BATCH = 100
_DETAIL_MAX = 300

#: Tests imported per invocation, across all its suites (ADR 0057 §10); the rest are reported.
MAX_IMPORTED_TESTS = 20_000

#: Why a test was not imported (ADR 0057 §3). A test is never placed on a guessed asset.
UNMAPPED_REASONS = (
    "no_attachment",
    "unknown_node",
    "unnamed_node",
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

_CHECK_NAME_MAX = 256
_TYPE_MAX = 128
_SUITE_NAME_MAX = 128
#: Rows per INSERT, well inside a statement's bind-parameter limit.
_CHUNK = 2_000
_UNIQUE_ID = text("(external_ref ->> 'unique_id')")


@dataclass
class ImportReport:
    """What one invocation's import did, as stored on the pipeline run. Every test in the
    batch is counted exactly once across ``imported``, ``not_recorded_disabled``,
    ``already_imported``, ``failed``, ``unmapped``, ``duplicates`` and ``over_cap``."""

    imported: int = 0
    not_recorded_disabled: int = 0
    already_imported: int = 0
    failed: int = 0
    unmapped: Counter[str] = field(default_factory=Counter)
    duplicates: int = 0
    over_cap: int = 0
    suites_created: int = 0
    checks_created: int = 0
    checks_disabled: int = 0
    run_ids: list[uuid.UUID] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "imported": self.imported,
            "not_recorded_disabled": self.not_recorded_disabled,
            "already_imported": self.already_imported,
            "failed": self.failed,
            "unmapped": dict(sorted(self.unmapped.items())),
            "duplicates": self.duplicates,
            "over_cap": self.over_cap,
            "suites_created": self.suites_created,
            "checks_created": self.checks_created,
            "checks_disabled": self.checks_disabled,
            "runs": [str(rid) for rid in self.run_ids],
        }


@dataclass(frozen=True)
class _Placement:
    asset: Asset
    datasource: Connection
    target: dict[str, str]


@dataclass(frozen=True)
class _Scope:
    """Whose imported checks these are: one provider job on one connection."""

    provider: str
    connection_id: str
    job: str
    marker: str


def import_batch(
    session: Session, *, connection: Connection, batch: ExternalTestBatch
) -> ImportReport:
    """Import ``batch``, read through the orchestration ``connection``, and return the report.

    Each suite commits on its own and then runs the post-run hooks, so one suite's failure
    neither loses another's results nor their incidents; the failure is counted, not raised.
    A repeated call for the same invocation writes nothing.
    """
    if connection.type not in ORCHESTRATION_PROVIDERS:
        raise ValueError(f"not an orchestration connection: {connection.type}")
    scope = _Scope(
        provider=connection.type,
        connection_id=str(connection.id),
        job=batch.pipeline_or_dag_id,
        marker=import_marker(connection.type, batch.pipeline_or_dag_id, batch.provider_run_id),
    )
    report = ImportReport()
    distinct = tuple({r.unique_id: r for r in batch.results}.values())  # the last one wins
    report.duplicates = len(batch.results) - len(distinct)
    results = distinct[:MAX_IMPORTED_TESTS]
    report.over_cap = len(distinct) - len(results)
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

    placed_in: dict[str, uuid.UUID] = {}
    for asset_results in by_asset.values():
        placement = placements[asset_results[0].unique_id]
        try:
            run_id, suite_id = _import_suite(
                session, placement, asset_results, scope, batch, report
            )
        except Exception:
            session.rollback()
            report.failed += len(asset_results)
            log.exception(
                "test_results_import_suite_failed",
                asset_id=str(placement.asset.id),
                tests=len(asset_results),
            )
            continue
        placed_in.update((r.unique_id, suite_id) for r in asset_results)
        if run_id is not None:
            report.run_ids.append(run_id)
            _after_run(session, run_id)

    try:
        report.checks_disabled = _disable_removed(
            session, scope, known=batch.known_tests, placed_in=placed_in
        )
        session.commit()
    except Exception:
        session.rollback()
        log.exception("test_results_import_sweep_failed", job=scope.job)
    log.info("test_results_imported", provider=scope.provider, **report.as_dict())
    return report


def _import_suite(
    session: Session,
    placement: _Placement,
    results: list[ExternalTestResult],
    scope: _Scope,
    batch: ExternalTestBatch,
    report: ImportReport,
) -> tuple[uuid.UUID | None, uuid.UUID]:
    """One asset's suite, checks and import run, committed. Returns the run (None when the
    invocation was imported before, or when every check is switched off) and the suite."""
    existing = session.scalar(
        select(Suite.id).where(
            Suite.asset_id == placement.asset.id, Suite.origin == IMPORTED_ORIGIN
        )
    )
    if existing is not None and session.scalar(
        select(Run.id).where(Run.suite_id == existing, Run.triggered_by == scope.marker)
    ):
        # A replay changes nothing, not even the checks.
        report.already_imported += len(results)
        return None, existing
    suite = _imported_suite(session, placement, scope=scope, report=report)
    check_ids = _upsert_checks(session, suite, results, scope=scope, report=report)
    enabled = set(
        session.scalars(
            select(Check.id).where(Check.id.in_(check_ids.values()), Check.enabled.is_(True))
        )
    )
    recorded = [r for r in results if check_ids.get(r.unique_id) in enabled]
    report.not_recorded_disabled += len(results) - len(recorded)
    run_id = (
        _write_run(session, suite, recorded, check_ids, scope=scope, batch=batch)
        if recorded
        else None
    )
    session.commit()
    if recorded and run_id is None:
        report.already_imported += len(recorded)  # a concurrent import of this invocation won
    elif run_id is not None:
        report.imported += len(recorded)
    return run_id, suite.id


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
            report.unmapped["unknown_node"] += 1
            log.warning("test_results_import_unknown_node", node=node)
        else:
            name = canonical_name(batch.adapter_type, batch.datasets[node])
            if name:
                names[result.unique_id] = name
            else:
                report.unmapped["unnamed_node"] += 1
    if not names:
        return {}
    namespace = resolve_namespace(session, connection=connection, names=sorted(set(names.values())))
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
    session: Session, placement: _Placement, *, scope: _Scope, report: ImportReport
) -> Suite:
    """The asset's one imported suite, created with no owner when it has none (ADR 0057 §4)."""
    created = session.execute(
        pg_insert(Suite)
        .values(
            id=uuid.uuid4(),
            name=f"{scope.provider} tests: {placement.asset.name}"[:_SUITE_NAME_MAX],
            description=f"Results of the tests {scope.provider} ran on this table, imported "
            "read-only.",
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


def _chunks(rows: Sequence[dict[str, Any]]) -> Iterator[Sequence[dict[str, Any]]]:
    for start in range(0, len(rows), _CHUNK):
        yield rows[start : start + _CHUNK]


def _upsert_checks(
    session: Session,
    suite: Suite,
    results: list[ExternalTestResult],
    *,
    scope: _Scope,
    report: ImportReport,
) -> dict[str, uuid.UUID]:
    """One check per test, keyed by its ``unique_id``; a person's dimension, tags and switch are
    kept, and a test the import switched off as removed is switched on again."""
    rows = [
        {
            "id": uuid.uuid4(),
            "suite_id": suite.id,
            "name": result.name[:_CHECK_NAME_MAX],
            "kind": IMPORTED_KIND,
            "engine": EXTERNAL_ENGINE,
            "origin": IMPORTED_ORIGIN,
            "expectation_type": result.test_type[:_TYPE_MAX],
            "dimension": result.dimension if result.dimension in DQ_DIMENSIONS else None,
            "config": {},
            "enabled": True,
            "external_ref": {
                "provider": scope.provider,
                "connection_id": scope.connection_id,
                "job": scope.job,
                "unique_id": result.unique_id,
                "test_type": result.test_type,
                "column": result.column,
            },
        }
        for result in results
    ]
    check_ids: dict[str, uuid.UUID] = {}
    for chunk in _chunks(rows):
        statement = pg_insert(Check).values(list(chunk))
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
        check_ids.update((unique_id, check_id) for check_id, unique_id, _ in returned)
    return check_ids


def _write_run(
    session: Session,
    suite: Suite,
    results: list[ExternalTestResult],
    check_ids: dict[str, uuid.UUID],
    *,
    scope: _Scope,
    batch: ExternalTestBatch,
) -> uuid.UUID | None:
    """The suite's import run with its already-final results; None when another import of
    this invocation wrote it first."""
    started = [r.started_at for r in results if r.started_at is not None]
    finished = [r.completed_at for r in results if r.completed_at is not None]
    run_id = session.execute(
        pg_insert(Run)
        .values(
            id=uuid.uuid4(),
            suite_id=suite.id,
            asset_id=suite.asset_id,
            status="running",
            triggered_by=scope.marker,
            started_at=min(started, default=batch.generated_at) or func.now(),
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
        _result_row(run_id, check_ids[r.unique_id], r, provider=scope.provider) for r in results
    ]
    for chunk in _chunks(rows):
        session.execute(pg_insert(Result).values(list(chunk)))
    session.execute(
        update(Run)
        .where(Run.id == run_id)
        .values(
            status="succeeded",
            finished_at=max(finished, default=batch.generated_at) or func.now(),
            **recorded_outcome_values(session, run_id),
        )
    )
    result_rollup.roll_up_run(session, run_id)
    return run_id


def _result_row(
    run_id: uuid.UUID, check_id: uuid.UUID, result: ExternalTestResult, *, provider: str
) -> dict[str, Any]:
    """The provider's count of failing rows is the metric; no row, message or SQL is stored
    (ADR 0057 §7)."""
    status = _RESULT_STATUS.get(result.status)
    if status is None:
        log.warning("test_results_import_unknown_status", status=result.status)
        status = "error"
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


def _disable_removed(
    session: Session, scope: _Scope, *, known: frozenset[str], placed_in: dict[str, uuid.UUID]
) -> int:
    """Switch off, never delete, this job's imported checks whose test the project no longer
    defines, or that now land in another suite (the model moved), so their history stays
    (ADR 0057 §4). Only checks still on are switched off and marked, so a check a person
    switched off is never switched back on by the import. An empty ``known`` means the
    provider did not say, not that every test was removed."""
    unique_id = Check.external_ref["unique_id"].astext
    mine = (
        Check.origin == IMPORTED_ORIGIN,
        Check.enabled.is_(True),
        Check.external_ref["provider"].astext == sql_constant(scope.provider),
        Check.external_ref["connection_id"].astext == scope.connection_id,
        Check.external_ref["job"].astext == scope.job,
    )
    stale: set[uuid.UUID] = set()
    if known:
        stale.update(
            session.scalars(select(Check.id).where(*mine, unique_id.not_in(sorted(known))))
        )
    if placed_in:
        for check_id, suite_id, uid in session.execute(
            select(Check.id, Check.suite_id, unique_id).where(
                *mine, unique_id.in_(sorted(placed_in))
            )
        ):
            if placed_in[uid] != suite_id:
                stale.add(check_id)
    if not stale:
        return 0
    session.execute(
        update(Check)
        .where(Check.id.in_(stale))
        .values(
            enabled=False,
            external_ref=Check.external_ref.op("||")(text("""'{"removed": true}'::jsonb""")),
            updated_at=func.now(),
        )
        .execution_options(synchronize_session=False)
    )
    return len(stale)


def _after_run(session: Session, run_id: uuid.UUID) -> None:
    """The hooks a finished run calls: incidents first, so the alert can cite one, then the
    alert and the owners' notifications (ADR 0057 §9). Each never raises; a rollback before
    each keeps one hook's failed transaction from failing the next."""
    session.rollback()
    opened = incident_service.sync_incidents_for_run(session, run_id=run_id)
    session.rollback()
    alert_dispatch.publish_run_outcome(session, run_id=run_id)
    session.rollback()
    owner_routing.route_opened_incidents(session, opened)


def import_marker(provider: str, job: str, provider_run_id: str) -> str:
    """The ``triggered_by`` of every run one invocation's import wrote (ADR 0057 §6)."""
    return f"{IMPORT_RUN_PREFIX}:{provider}:{job}:{provider_run_id}"


def imported_runs(
    session: Session, pipeline_runs: Sequence[PipelineRun], *, visible_suite_ids: Any
) -> dict[uuid.UUID, tuple[list[Run], bool]]:
    """Each pipeline run's import runs the caller can see, newest first, and whether any it
    cannot see exist. ``visible_suite_ids`` is a suite-id select or collection."""
    by_marker = {
        import_marker(pr.provider, pr.pipeline_or_dag_id, pr.provider_run_id): pr.id
        for pr in pipeline_runs
    }
    out: dict[uuid.UUID, tuple[list[Run], bool]] = {pr.id: ([], False) for pr in pipeline_runs}
    if not by_marker:
        return out
    rows = session.execute(
        select(Run, Run.suite_id.in_(visible_suite_ids))
        .where(Run.triggered_by.in_(list(by_marker)))
        .order_by(Run.created_at.desc(), Run.id)
    ).tuples()
    for run, visible in rows:
        pipeline_run_id = by_marker[str(run.triggered_by)]
        shown, _ = out[pipeline_run_id]
        if visible:
            shown.append(run)
        else:
            out[pipeline_run_id] = (shown, True)
    return out


def import_reader(connection: Connection) -> Callable[..., Any] | None:
    """The provider's ``read_test_results`` when the connection opted in, else None. The one
    place the capability and the ``import_test_results`` setting are checked (ADR 0057 §1-2)."""
    if (connection.config or {}).get("import_test_results") is not True:
        return None
    try:
        provider_impl = get_orchestration_provider(connection.type)
    except UnsupportedProviderError:
        return None
    reader = getattr(provider_impl, "read_test_results", None)
    return reader if callable(reader) else None


def mark_queued(session: Session, pipeline_run: PipelineRun) -> None:
    """Mark a finished run as awaiting its import before the task is queued, so the retry
    sweep recovers it if the broker, the worker or the first attempt loses it."""
    session.execute(
        update(PipelineRun)
        .where(PipelineRun.id == pipeline_run.id, PipelineRun.test_results_import.is_(None))
        .values(
            test_results_pending_since=func.now(),
            test_results_import={"status": "queued"},
        )
        .execution_options(synchronize_session=False)
    )
    session.commit()


def import_pipeline_run(
    session: Session, *, pipeline_run_id: uuid.UUID, secret_store: SecretStore, now: datetime
) -> str:
    """Read one finished pipeline run's test results and import them, recording the outcome on
    the run (ADR 0057 §1). Missing or stale artefacts, a failed read and an import that failed
    in whole or in part leave the run pending, retried until `PENDING_WINDOW` has passed since
    the first attempt; malformed artefacts and an invalid config are final at once, and artefacts
    a newer build has replaced once `SUPERSEDED_GRACE` has passed. Returns the
    outcome: ``imported``, ``pending``, ``unavailable``, ``partial``, ``failed``, ``off`` or
    ``not_found``."""
    pipeline_run = session.get(PipelineRun, pipeline_run_id)
    if pipeline_run is None:
        return "not_found"
    state = pipeline_run.test_results_import or {}
    if state.get("status") in FINAL_STATUSES:
        # Queued again (a redelivered callback, a poll after the callback): the first outcome
        # stands, and a replay never overwrites its report.
        return str(state["status"])
    connection = session.get(Connection, pipeline_run.connection_id)
    reader = import_reader(connection) if connection is not None else None
    if connection is None or reader is None:
        # Turned off since it was queued: what was imported stays, and nothing is retried.
        _record(
            session,
            pipeline_run,
            pending_since=None,
            state=(
                {
                    **state,
                    "status": "unavailable",
                    "reason": "turned_off",
                    "last_reason": state.get("reason"),
                    "at": now.isoformat(),
                }
                if state
                else None
            ),
        )
        return "off"
    try:
        secret = secret_store.get(connection.secret_ref) if connection.secret_ref else None
        outcome = reader(dict(connection.config), secret, pipeline_run)
    except ValidationError:
        session.rollback()
        log.warning("test_results_config_invalid", pipeline_run_id=str(pipeline_run_id))
        return _retry_or_final(
            session,
            pipeline_run,
            now=now,
            reason="config_invalid",
            final_status="unavailable",
            final_reason="config_invalid",
            final_now=True,
        )
    except Exception:
        session.rollback()
        # The exception text can carry a store URL or credential fragment: logged, not stored.
        log.warning("test_results_read_failed", pipeline_run_id=str(pipeline_run_id), exc_info=True)
        outcome = ExternalTestsUnavailable("missing", "read_failed")
    if isinstance(outcome, ExternalTestsUnavailable):
        malformed = outcome.reason == "malformed"
        since = pipeline_run.test_results_pending_since or now
        superseded = _superseded(outcome, pipeline_run) and now - since >= SUPERSEDED_GRACE
        return _retry_or_final(
            session,
            pipeline_run,
            now=now,
            reason=outcome.reason,
            detail=outcome.detail,
            final_status="unavailable",
            final_reason=(
                "malformed" if malformed else "superseded" if superseded else "timed_out"
            ),
            final_now=malformed or superseded,
        )
    try:
        report = import_batch(session, connection=connection, batch=outcome)
    except Exception:
        session.rollback()
        log.exception("test_results_import_failed", pipeline_run_id=str(pipeline_run_id))
        return _retry_or_final(
            session, pipeline_run, now=now, reason="import_error", final_status="failed"
        )
    if report.failed:
        # Each suite commits alone and a replay skips the ones that did, so a retry is safe.
        return _retry_or_final(
            session,
            pipeline_run,
            now=now,
            reason="partial",
            final_status="partial",
            extra=report.as_dict(),
        )
    _record(
        session,
        pipeline_run,
        pending_since=None,
        state={"status": "imported", "at": now.isoformat(), **report.as_dict()},
    )
    return "imported"


def _superseded(outcome: ExternalTestsUnavailable, pipeline_run: PipelineRun) -> bool:
    """Stale artefacts written after the run finished come from a newer build, which replaced
    the run's own for good. Unknown or naive times prove nothing, so the run is retried."""
    written, finished = outcome.generated_at, pipeline_run.finished_at
    if outcome.reason != "stale" or written is None or finished is None:
        return False
    if written.tzinfo is None or finished.tzinfo is None:
        return False
    return written > finished


def _retry_or_final(
    session: Session,
    pipeline_run: PipelineRun,
    *,
    now: datetime,
    reason: str,
    final_status: str,
    detail: str = "",
    final_reason: str = "timed_out",
    final_now: bool = False,
    extra: dict[str, Any] | None = None,
) -> str:
    previous = (pipeline_run.test_results_import or {}).get("status")
    since = pipeline_run.test_results_pending_since or now
    state = {
        "reason": reason,
        "detail": detail[:_DETAIL_MAX],
        "at": now.isoformat(),
        **(extra or {}),
    }
    if final_now or now - since >= PENDING_WINDOW:
        _record(
            session,
            pipeline_run,
            pending_since=None,
            state={**state, "status": final_status, "reason": final_reason, "last_reason": reason},
        )
        log.warning(
            "test_results_import_given_up",
            pipeline_run_id=str(pipeline_run.id),
            status=final_status,
            reason=final_reason,
            last_reason=reason,
            detail=state["detail"],
        )
        return final_status
    _record(session, pipeline_run, pending_since=since, state={**state, "status": "pending"})
    if previous != "pending":
        log.info("test_results_pending", pipeline_run_id=str(pipeline_run.id), reason=reason)
    return "pending"


def _record(
    session: Session,
    pipeline_run: PipelineRun,
    *,
    pending_since: datetime | None,
    state: dict[str, Any] | None,
) -> None:
    # Never over a final outcome: a slower overlapping attempt (the task and the sweep, two
    # sweeps) must not turn an imported run back into a pending one.
    status = func.coalesce(PipelineRun.test_results_import["status"].astext, "")
    session.execute(
        update(PipelineRun)
        .where(PipelineRun.id == pipeline_run.id, status.not_in(sorted(FINAL_STATUSES)))
        .values(test_results_pending_since=pending_since, test_results_import=state)
        .execution_options(synchronize_session=False)
    )
    session.commit()


def retry_pending(session: Session, *, secret_store: SecretStore, now: datetime) -> dict[str, int]:
    """Retry the pipeline runs whose test results have not arrived, oldest first."""
    pending = session.execute(
        select(PipelineRun.id, PipelineRun.test_results_pending_since)
        .where(PipelineRun.test_results_pending_since.is_not(None))
        .order_by(PipelineRun.test_results_pending_since)
        .limit(RETRY_BATCH)
    ).all()
    outcomes: Counter[str] = Counter()
    for pipeline_run_id, since in pending:
        try:
            outcomes[
                import_pipeline_run(
                    session, pipeline_run_id=pipeline_run_id, secret_store=secret_store, now=now
                )
            ] += 1
        except Exception:
            session.rollback()
            outcomes["error"] += 1
            log.exception("test_results_retry_failed", pipeline_run_id=str(pipeline_run_id))
            if since is not None and now - since >= PENDING_WINDOW:
                # A run that keeps raising is given up like any other, so it cannot hold the
                # head of the queue for ever.
                _give_up_after_errors(session, pipeline_run_id, now=now)
    return dict(outcomes)


def _give_up_after_errors(session: Session, pipeline_run_id: uuid.UUID, *, now: datetime) -> None:
    try:
        pipeline_run = session.get(PipelineRun, pipeline_run_id)
        if pipeline_run is not None:
            _record(
                session,
                pipeline_run,
                pending_since=None,
                state={"status": "failed", "reason": "retry_error", "at": now.isoformat()},
            )
    except Exception:
        session.rollback()
        log.exception("test_results_give_up_failed", pipeline_run_id=str(pipeline_run_id))
