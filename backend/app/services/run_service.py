"""GX-agnostic run core: drive the `Run` lifecycle via an injected `CheckRunner`."""

from __future__ import annotations

import copy
import uuid
from collections import Counter, defaultdict
from collections.abc import Callable, Hashable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from time import monotonic as _clock
from typing import Any, Literal, NamedTuple, cast, get_args

from sqlalchemy import delete, func, null, select, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session

from backend.app.core import platform_metrics
from backend.app.core.errors import DataQError
from backend.app.core.jsonsafe import sanitize_json
from backend.app.core.logging import get_logger
from backend.app.core.timeutil import as_utc
from backend.app.datasources.base import (
    SAMPLE_ROW_CAP,
    VALUE_SIGNAL_STATUS_KEY,
    VALUE_SIGNAL_SUMMARY_KEY,
    CheckOutcome,
    CheckRunner,
    CheckSpec,
    MonitorRunner,
    MonitorSpec,
    ValueSignalGate,
)
from backend.app.datasources.monitors import (
    AGGREGATE,
    AGGREGATE_CELL_VALUES,
    MONITOR_KINDS,
    PII_DRIFT,
    SCALAR_MONITOR_KINDS,
    STATEFUL_MONITOR_KINDS,
    monitor_expectation_type,
)
from backend.app.datasources.query_timeout import is_query_timeout_message, query_timeout_message
from backend.app.datasources.sql import strip_statement_echo
from backend.app.db.chunked_dml import CHUNK_SIZE, chunked_dml
from backend.app.db.literals import sql_constant
from backend.app.db.models import (
    CHECK_ORDER,
    COMPARISON_KIND,
    FAILING_TIERS,
    GX_ENGINE,
    IMPORTED_KIND,
    RESULT_OPERATIONAL_STATUSES,
    RESULT_STATUSES,
    RUN_STATUSES,
    SEVERITY_RANK,
    Asset,
    Check,
    CheckVersion,
    Result,
    Run,
    worst_severity,
)
from backend.app.services import (
    paging,
    privacy_settings_service,
    result_rollup,
    run_dispatch,
    suite_service,
)
from backend.app.services.classification_vocab import (
    DETECTED,
    copy_tags,
    fold_key,
    inherited_tag_columns,
)
from backend.app.services.column_classification import (
    ColumnClass,
    classify_column_with_basis,
    is_sensitive,
)
from backend.app.services.coverage_settings_service import SuiteCoverage
from backend.app.services.failure_classifier import safe_failure_reason
from backend.app.services.rollup import status_histograms
from backend.app.services.severity import resolve_status
from backend.app.services.value_set_guard import REDACTED_MARKER

log = get_logger(__name__)


def _now() -> datetime:
    return datetime.now(UTC)


def _build_result(
    run_id: uuid.UUID,
    check: Check,
    outcome: CheckOutcome,
    *,
    zero_sample: bool,
    coverage: SuiteCoverage | None = None,
    duration_ms: int | None = None,
) -> Result:
    """Map a check + its GX outcome to a `Result`, deriving the severity tier
    (ADR 0005/0016; the scalar persists as `metric_value`, ADR 0012).

    `zero_sample` is the EFFECTIVE privacy mode from
    `privacy_settings_service.zero_sample_mode`, resolved once per run by the
    caller rather than re-read per check (#1887).

    ``coverage`` supplies the thresholds of a check that inherits them (ADR 0047): its
    stored columns are not what it is banded against.
    """
    inherited = coverage.for_check(check) if coverage is not None else None
    thresholds: tuple[Decimal | None, Decimal | None, Decimal | None] = (
        check.warn_threshold,
        check.fail_threshold,
        check.critical_threshold,
    )
    if inherited is not None:
        sens = inherited.sensitivity
        thresholds = (Decimal(str(sens.warn)), Decimal(str(sens.fail)), Decimal(str(sens.critical)))
    status, metric = resolve_status(
        outcome,
        warn_threshold=thresholds[0],
        fail_threshold=thresholds[1],
        critical_threshold=thresholds[2],
    )
    # Zero-sample privacy mode (#1676): a workspace-level switch, so this is the ONE choke
    # point every check kind funnels through — gate it here and every reader (results API,
    # alerts, MCP) inherits the suppression from what's actually persisted.
    if outcome.errored:
        # One funnel to `observed_value` for every kind, so the #1203 strip can't diverge.
        error_message = strip_statement_echo(outcome.error_message)
        if is_query_timeout_message(error_message):  # the engine's text → the fixed reason (#2496)
            error_message = query_timeout_message()
        observed = {"error": error_message} if error_message else None
        # The provoking cell (#989) rides separately so the read layer can redact it — under
        # zero-sample mode it never leaves the runner at all, not even redacted.
        if (
            not zero_sample
            and outcome.observed_value
            and "unparsed_value" in outcome.observed_value
        ):
            observed = {**(observed or {}), **sanitize_json(outcome.observed_value)}
        sample = None
    else:
        observed = sanitize_json(outcome.observed_value)
        if zero_sample:
            if is_cell_scalar(outcome.expectation_type, observed):
                # An aggregate MIN/MAX's metric IS the cell; the verdict is already in `status`.
                metric = None
            observed = _strip_row_level_observed_value(
                observed, expectation_type=outcome.expectation_type
            )
        sample = None if zero_sample else sanitize_json(outcome.sample_failures)
    return Result(
        run_id=run_id,
        check_id=check.id,
        status=status,
        metric_value=metric,
        duration_ms=duration_ms,
        observed_value=observed,
        expected_value=sanitize_json(outcome.expected_value),
        sample_failures=sample,
        # Persisted on EVERY status, incl. `error` (#595).
        sampling=sanitize_json(outcome.sampling),
    )


_EXPECTATION_KIND = "expectation"


@dataclass(frozen=True)
class OutcomePhase:
    """One unit of execution: ``(check index, outcome)`` pairs plus whether the
    phase's rows may be committed as soon as built (#318) — see
    `_run_outcome_phases` for the publishability rule.
    """

    resolved: list[tuple[int, CheckOutcome]]
    publishable: bool
    #: False when the outcomes were recorded without evaluating anything (no engine or executor
    #: for the check), so they carry no runtime.
    evaluated: bool = True


def _run_outcome_phases(
    runner: CheckRunner,
    *,
    table: str,
    schema: str | None,
    checks: list[Check],
    index_columns: list[str] | None = None,
    comparison_executor: Callable[[Check], CheckOutcome] | None = None,
    stateful_monitor_executor: Callable[[Check], CheckOutcome] | None = None,
    value_signal_gate: ValueSignalGate | None = None,
    native_previous: Callable[[list[Check]], list[dict[str, Any] | None]] | None = None,
) -> Iterator[OutcomePhase]:
    """Run a suite's checks, dispatched by `check.kind` (ADR 0012), yielding each
    unit of execution as it resolves. ``native_previous`` supplies each batched native check's
    last evaluated ``observed_value`` (a DQX stream check resumes from it).
    """

    # Engine partition first (ADR 0036): native checks route via `run_native_check` when
    # advertised, else a per-check `error` — never a silent skip or a sibling-killing raise.
    def _engine(c: Check) -> str:
        return c.engine or GX_ENGINE

    advertised = frozenset(getattr(runner, "supported_native_engines", frozenset()))
    native_run = getattr(runner, "run_native_check", None)
    batch_run = getattr(runner, "run_native_checks", None)
    batched: set[int] = set()
    if callable(batch_run):
        # A runner with a batch hook evaluates each engine's checks together — DQX pays one
        # workspace job per run, not one per check.
        by_engine: dict[str, list[int]] = {}
        for i, c in enumerate(checks):
            if _engine(c) != GX_ENGINE and _engine(c) in advertised:
                by_engine.setdefault(_engine(c), []).append(i)
        for engine, indices in by_engine.items():
            batch_kwargs: dict[str, Any] = {}
            if native_previous is not None:
                batch_kwargs["previous"] = native_previous([checks[i] for i in indices])
            outcomes = cast(
                list[CheckOutcome],
                batch_run(
                    engine,
                    [
                        (checks[i].kind, checks[i].expectation_type, dict(checks[i].config))
                        for i in indices
                    ],
                    table=table,
                    schema=schema,
                    **batch_kwargs,
                ),
            )
            batched.update(indices)
            yield OutcomePhase(resolved=list(zip(indices, outcomes, strict=True)), publishable=True)
    for i, c in enumerate(checks):
        engine = _engine(c)
        if engine == GX_ENGINE or i in batched:
            continue
        if engine in advertised and callable(native_run):
            outcome = cast(
                CheckOutcome,
                native_run(
                    kind=c.kind,
                    expectation_type=c.expectation_type,
                    config=dict(c.config),
                    table=table,
                    schema=schema,
                ),
            )
        else:
            outcome = _executor_outcome(
                None,
                c,
                missing=(
                    f"engine '{engine}' is not available on this "
                    "connection — the check was authored for a "
                    "platform-native engine this deployment cannot run "
                    "(ADR 0036); re-check the connection's engine "
                    "capabilities or re-point the check to 'gx'"
                ),
            )
        yield OutcomePhase(
            resolved=[(i, outcome)],
            publishable=True,
            evaluated=engine in advertised and callable(native_run),
        )
    checks_gx = [(i, c) for i, c in enumerate(checks) if _engine(c) == GX_ENGINE]
    expectation_idx = [i for i, c in checks_gx if c.kind == _EXPECTATION_KIND]
    monitor_idx = [i for i, c in checks_gx if c.kind in SCALAR_MONITOR_KINDS]
    stateful_idx = [i for i, c in checks_gx if c.kind in STATEFUL_MONITOR_KINDS]
    comparison_idx = [i for i, c in checks_gx if c.kind == COMPARISON_KIND]
    handled = {_EXPECTATION_KIND, *MONITOR_KINDS, COMPARISON_KIND}
    # GX partition only: native-engine checks were already resolved above.
    unsupported = sorted({c.kind for _, c in checks_gx if c.kind not in handled})
    if unsupported:
        raise NotImplementedError(f"no run path for check kind(s) {', '.join(unsupported)}")

    for i in comparison_idx:
        yield OutcomePhase(
            resolved=[
                (
                    i,
                    _executor_outcome(
                        comparison_executor,
                        checks[i],
                        missing=(
                            "comparison checks need the comparison run path (no executor "
                            "supplied on this caller — ADR 0015)"
                        ),
                    ),
                )
            ],
            publishable=True,
            evaluated=comparison_executor is not None,
        )
    if expectation_idx:
        specs = [
            CheckSpec(expectation_type=checks[i].expectation_type, kwargs=dict(checks[i].config))
            for i in expectation_idx
        ]
        # Only runners that advertise it take the gate (#2014) — the SQL lanes; a frame lane
        # already carries the population signal in its own locator list.
        extra: dict[str, Any] = {}
        if value_signal_gate is not None and getattr(runner, "accepts_value_signal_gate", False):
            extra["value_signal_gate"] = value_signal_gate
        suite_outcome = runner.run_checks(
            table=table, schema=schema, checks=specs, index_columns=index_columns, **extra
        )
        # One atomic GX batch; `strict=True` keeps a wrong-arity runner loud.
        yield OutcomePhase(
            resolved=list(zip(expectation_idx, suite_outcome.checks, strict=True)),
            publishable=True,
        )
    if monitor_idx:
        # Never `isinstance(runner, MonitorRunner)` (#429): a runtime_checkable
        # Protocol matches on method NAME alone and would TypeError at the call.
        supported = frozenset(getattr(runner, "supported_monitor_kinds", frozenset()))
        unsupported_kinds = sorted({checks[i].kind for i in monitor_idx} - supported)
        if unsupported_kinds:
            raise NotImplementedError(
                f"{type(runner).__name__} does not support monitor kind(s) "
                f"{', '.join(unsupported_kinds)} — these need a monitor-capable "
                "datasource (Snowflake / Unity Catalog / PostgreSQL / MySQL / Trino / "
                "SQL Server / Athena / Redshift / BigQuery / Iceberg / ADLS Gen2 / S3 / GCS)"
            )
        if not callable(getattr(runner, "run_monitors", None)):
            raise NotImplementedError(
                f"{type(runner).__name__} advertises monitor kinds but implements "
                "no run_monitors — runner capability and implementation drifted"
            )
        monitor_runner = cast(MonitorRunner, runner)
        monitors = [
            MonitorSpec(kind=checks[i].kind, config=dict(checks[i].config)) for i in monitor_idx
        ]
        monitor_outcomes = monitor_runner.run_monitors(
            table=table, schema=schema, monitors=monitors
        )
        yield OutcomePhase(
            resolved=list(zip(monitor_idx, monitor_outcomes, strict=True)),
            publishable=True,
        )
    # LAST and unpublishable: baseline writes must ride the terminal commit (#318).
    for i in stateful_idx:
        yield OutcomePhase(
            resolved=[
                (
                    i,
                    _executor_outcome(
                        stateful_monitor_executor,
                        checks[i],
                        missing=(
                            "stateful monitor kinds need the baseline-diff run path (no "
                            "executor supplied on this caller — #592)"
                        ),
                    ),
                )
            ],
            publishable=False,
            evaluated=stateful_monitor_executor is not None,
        )


def _executor_outcome(
    executor: Callable[[Check], CheckOutcome] | None,
    check: Check,
    *,
    missing: str,
) -> CheckOutcome:
    """Run an injected per-check executor, or report its absence as an operational
    ``error`` (#122) — never a raise, so siblings still run.
    """
    if executor is None:
        return CheckOutcome(
            expectation_type=check.expectation_type,
            success=False,
            errored=True,
            error_message=missing,
        )
    return executor(check)


def latest_evaluated_observed(session: Session, checks: list[Check]) -> list[dict[str, Any] | None]:
    """Each check's most recent evaluated (not skip/error) ``observed_value``, in order.

    A persisted result is the only resume point a DQX stream check has, so a job whose result
    was discarded is re-read next run rather than skipped."""
    ids = [c.id for c in checks if c.id is not None]
    latest: dict[uuid.UUID, dict[str, Any] | None] = {}
    if ids:
        rows = session.execute(
            select(Result.check_id, Result.observed_value)
            .where(
                Result.check_id.in_(ids),
                Result.status.not_in(RESULT_OPERATIONAL_STATUSES),
            )
            .order_by(Result.check_id, Result.created_at.desc(), Result.id.desc())
            .distinct(Result.check_id)
        )
        latest = dict(rows.tuples().all())
    return [latest.get(c.id) for c in checks]


def _duration_shares(elapsed_s: float, phase: OutcomePhase) -> list[int | None]:
    """Each check's share, in ms, of the wall time of the step that evaluated it: checks
    evaluated together (one GX batch, the monitors, a DQX job) split it evenly, the remainder
    of the rounding going one ms at a time to the first, so the shares add up to the step.
    A step that evaluated nothing records no runtime."""
    n_checks = len(phase.resolved)
    if not phase.evaluated:
        return [None] * n_checks
    base, remainder = divmod(round(elapsed_s * 1000), n_checks) if n_checks else (0, 0)
    return [base + (1 if k < remainder else 0) for k in range(n_checks)]


def _cancelled_mid_run(session: Session, run: Run) -> bool:
    """Did a cancel commit (from the API session) while this run was executing?"""
    if session.scalar(select(Run.status).where(Run.id == run.id)) != "cancelled":
        return False
    session.refresh(run)
    return True


def discard_run_results(session: Session, run_id: uuid.UUID) -> None:
    """Drop every result row a run wrote — staged AND committed (#318)."""
    session.rollback()
    try:
        session.execute(delete(Result).where(Result.run_id == run_id))
        session.commit()
    except Exception:
        session.rollback()
        log.exception("run_partial_results_discard_failed", run_id=str(run_id))


def execute_run(
    session: Session,
    *,
    run: Run,
    checks: list[Check],
    runner: CheckRunner,
    table: str,
    schema: str | None = None,
    index_columns: list[str] | None = None,
    comparison_executor: Callable[[Check], CheckOutcome] | None = None,
    stateful_monitor_executor: Callable[[Check], CheckOutcome] | None = None,
    value_signal_gate: ValueSignalGate | None = None,
    coverage: SuiteCoverage | None = None,
) -> Run:
    """Run ``checks`` against ``table`` via ``runner`` and persist the outcome."""
    if not begin_run(session, run):
        return run
    # Resolved once per run, not per check: the switch is a workspace setting read
    # per task (#1887), and a run must persist under one consistent policy.
    zero_sample = privacy_settings_service.zero_sample_mode(session)
    if zero_sample:
        # No sample is persisted, so the population query (#2014) would pull up to 5,000 raw
        # failing values into the worker only to discard them.
        value_signal_gate = None
    session.commit()
    log.info(
        "run_started",
        run_id=str(run.id),
        suite_id=str(run.suite_id),
        n_checks=len(checks),
        table=table,
    )

    # Any failure drives the run terminal-'failed', never stuck 'running'; only
    # scalars cross phases — retaining CheckOutcomes is the #595 memory hazard.
    suite_success = True
    n_results = 0
    published = False
    # A pii_drift check records its detections in the last phase, and they commit with the run.
    # Published earlier, this run's samples would be readable before the detection that masks
    # them exists (#2476), so the whole run lands in the terminal commit instead.
    hold_until_terminal = any(c.kind == PII_DRIFT for c in checks)
    try:
        phases = _run_outcome_phases(
            runner,
            table=table,
            schema=schema,
            checks=checks,
            index_columns=index_columns,
            comparison_executor=comparison_executor,
            stateful_monitor_executor=stateful_monitor_executor,
            value_signal_gate=value_signal_gate,
            native_previous=lambda batch: latest_evaluated_observed(session, batch),
        )
        while True:
            # Each step is timed with the reads it makes itself, never the persisting below.
            started = _clock()
            phase = next(phases, None)
            if phase is None:
                break
            shares = _duration_shares(_clock() - started, phase)
            rows = [
                _build_result(
                    run.id,
                    checks[i],
                    check_outcome,
                    zero_sample=zero_sample,
                    coverage=coverage,
                    duration_ms=share,
                )
                for (i, check_outcome), share in zip(phase.resolved, shares, strict=True)
            ]
            session.add_all(rows)
            suite_success = suite_success and all(oc.success for _, oc in phase.resolved)
            n_results += len(rows)
            # Cooperative cancellation: a committed cancel must not be overwritten.
            if _cancelled_mid_run(session, run):
                _discard_results_if_any(session, run, published=published)
                log.info("run_cancelled_during_execution", run_id=str(run.id))
                return run
            if hold_until_terminal or not phase.publishable:
                continue
            session.commit()
            published = True
        if _cancelled_mid_run(session, run):
            _discard_results_if_any(session, run, published=published)
            log.info("run_cancelled_during_execution", run_id=str(run.id))
            return run
        if not _mark_succeeded(session, run):
            # Lost the race: the confirmed cancel stays authoritative (#318 G4).
            _discard_results_if_any(session, run, published=published)
            session.refresh(run)
            log.info("run_cancelled_during_execution", run_id=str(run.id))
            return run
    except Exception as exc:
        _discard_results_if_any(session, run, published=published)
        # A cancelled run that also errored stays 'cancelled'.
        if _cancelled_mid_run(session, run):
            log.info("run_cancelled_during_execution", run_id=str(run.id))
            return run
        run.status = "failed"
        run.finished_at = _now()
        # Redaction-safe reason (#605/#595): raw text can carry DSN/credential/cell
        # fragments — those stay in the server log, never the persisted reason.
        run.failure_reason = safe_failure_reason(exc)
        session.commit()
        log.exception("run_failed", run_id=str(run.id), table=table)
        return run

    log.info(
        "run_completed",
        run_id=str(run.id),
        suite_success=suite_success,
        n_results=n_results,
    )
    return run


def _mark_succeeded(session: Session, run: Run) -> bool:
    """Flip a still-``running`` run to ``succeeded``; return whether it won (#318 G4)."""
    finished = _now()
    recorded = recorded_outcome_values(session, run.id)
    result = session.execute(
        update(Run)
        .where(Run.id == run.id, Run.status == "running")
        .values(status="succeeded", finished_at=finished, failure_reason=None, **recorded)
    )
    won = cast("CursorResult[Any]", result).rowcount == 1
    if won:
        # With the status, in one transaction: the run is never visible as succeeded with its
        # results counted neither from the summary nor, as an un-added run, from `results`.
        result_rollup.roll_up_run(session, run.id)
    session.commit()
    if not won:
        return False
    # Mirror onto the ORM object: the Core UPDATE bypassed it and callers read it.
    run.status = "succeeded"
    run.finished_at = finished
    run.failure_reason = None
    for name, value in recorded.items():
        setattr(run, name, value)
    return True


def recorded_outcome_values(session: Session, run_id: uuid.UUID) -> dict[str, Any]:
    """The `Run.recorded_*` values for a run's result rows as they stand now (#2348).

    Called as a run succeeds, so the outcome survives a later check deletion, which
    CASCADE-deletes that check's results.
    """
    session.flush()
    by_status = status_histograms(session, [run_id]).get(run_id, {})
    total, passed, worst = outcome_from_histogram(by_status)
    return {
        "recorded_results_total": sum(by_status.values()),
        "recorded_checks_total": total,
        "recorded_checks_passed": passed,
        "recorded_worst_severity": worst,
    }


def _discard_results_if_any(session: Session, run: Run, *, published: bool) -> None:
    """`discard_run_results`, skipped when no phase ever committed."""
    if published:
        discard_run_results(session, run.id)
    else:
        session.rollback()


def skip_run(session: Session, *, run: Run, checks: list[Check], reason: str) -> Run:
    """Record a run that had nothing to evaluate — every check `skip`ped (#122)."""
    if not begin_run(session, run):
        return run
    session.commit()
    rows = [
        Result(run_id=run.id, check_id=check.id, status="skip", observed_value={"reason": reason})
        for check in checks
    ]
    session.add_all(rows)
    run.status = "succeeded"
    run.finished_at = _now()
    for name, value in recorded_outcome_values(session, run.id).items():
        setattr(run, name, value)
    session.flush()
    result_rollup.roll_up_run(session, run.id)
    session.commit()
    log.info("run_skipped", run_id=str(run.id), reason=reason, n_checks=len(checks))
    return run


# ── read model ── every list query filters by accessible suites: the API layer's
# `require_permission` gates single lookups, this is the defence-in-depth filter.


class RunFilterInvalidError(DataQError):
    status_code = 422
    code = "run_filter_invalid"


def validate_read_filters(
    status: str | None = None,
    *,
    since_hours: float | None = None,
    until_hours: float | None = None,
) -> None:
    """422 on a `/runs` filter value outside its closed vocabulary or shape."""
    if status is not None and status not in RUN_STATUSES:
        raise RunFilterInvalidError(
            f"invalid run status {status!r}", detail={"allowed": list(RUN_STATUSES)}
        )
    if since_hours is not None and since_hours <= 0:
        raise RunFilterInvalidError(f"since_hours must be positive, got {since_hours!r}")
    if until_hours is not None and until_hours < 0:
        raise RunFilterInvalidError(f"until_hours must not be negative, got {until_hours!r}")
    if since_hours is not None and until_hours is not None and until_hours >= since_hours:
        # since_hours/until_hours are both "N hours ago" offsets from now, so the
        # window is [now - since_hours, now - until_hours] — until must be the
        # MORE RECENT bound, i.e. the smaller offset.
        raise RunFilterInvalidError(
            f"until_hours ({until_hours!r}) must be less than since_hours ({since_hours!r})"
        )


def _run_filters(
    *,
    user_id: uuid.UUID,
    suite_id: uuid.UUID | None,
    status: str | None,
    include_all: bool,
    since_hours: float | None = None,
    until_hours: float | None = None,
    trigger: str | None = None,
    created_from: datetime | None = None,
    created_until: datetime | None = None,
    exclude_run_id: uuid.UUID | None = None,
) -> list[Any]:
    """The ONE `WHERE` chain shared by :func:`list_runs` and :func:`count_runs`."""
    conditions: list[Any] = [
        suite_service.accessible_suite_filter(Run.suite_id, user_id, include_all=include_all)
    ]
    if suite_id is not None:
        conditions.append(Run.suite_id == suite_id)
    if status is not None:
        conditions.append(Run.status == status)
    if since_hours is not None:
        conditions.append(Run.created_at >= _now() - timedelta(hours=since_hours))
    if until_hours is not None:
        conditions.append(Run.created_at <= _now() - timedelta(hours=until_hours))
    if trigger is not None:
        conditions.append(Run.triggered_by.startswith(f"{trigger}:", autoescape=True))
    if created_from is not None:
        conditions.append(Run.created_at >= created_from)
    if created_until is not None:
        conditions.append(Run.created_at < created_until)
    if exclude_run_id is not None:
        conditions.append(Run.id != exclude_run_id)
    return conditions


def list_runs(
    session: Session,
    *,
    user_id: uuid.UUID,
    suite_id: uuid.UUID | None = None,
    status: str | None = None,
    limit: int = 50,
    offset: int = 0,
    include_all: bool = False,
    since_hours: float | None = None,
    until_hours: float | None = None,
    trigger: str | None = None,
    created_from: datetime | None = None,
    created_until: datetime | None = None,
    exclude_run_id: uuid.UUID | None = None,
    after: paging.Position | None = None,
) -> list[Run]:
    """Runs for suites the user can access, newest first (`created_at` desc,
    `id` desc tie-break — the same total-order paging shape `/pipeline_runs`
    and `/incidents` use, since `created_at` alone ties within one transaction).

    ``after`` starts the page after that position instead of at ``offset`` (#1987).

    ``since_hours``/``until_hours`` are relative offsets from now ("N hours
    ago"), not absolute timestamps — a caller (LLM or otherwise) states a
    window in terms it already has ("today" -> ``since_hours=24``) without
    needing to know the server's current time.
    """
    stmt = (
        select(Run)
        .where(
            *_run_filters(
                user_id=user_id,
                suite_id=suite_id,
                status=status,
                include_all=include_all,
                since_hours=since_hours,
                until_hours=until_hours,
                trigger=trigger,
                created_from=created_from,
                created_until=created_until,
                exclude_run_id=exclude_run_id,
            )
        )
        .order_by(Run.created_at.desc(), Run.id.desc())
        .limit(limit)
        .offset(offset)
    )
    if after is not None:
        stmt = stmt.where(paging.after(Run.created_at, Run.id, after))
    return list(session.scalars(stmt))


def count_runs(
    session: Session,
    *,
    user_id: uuid.UUID,
    suite_id: uuid.UUID | None = None,
    status: str | None = None,
    include_all: bool = False,
    since_hours: float | None = None,
    until_hours: float | None = None,
    trigger: str | None = None,
    created_from: datetime | None = None,
    created_until: datetime | None = None,
    exclude_run_id: uuid.UUID | None = None,
) -> int:
    """Total runs matching the SAME visibility + filters as :func:`list_runs`,
    unaffected by its `limit`/`offset` (#1108 — the `/assets` `X-Total-Count`
    shape: `/runs` had `limit` only and could not be paged at all). Shares
    :func:`_run_filters` with the list so the two cannot drift.
    """
    stmt = (
        select(func.count())
        .select_from(Run)
        .where(
            *_run_filters(
                user_id=user_id,
                suite_id=suite_id,
                status=status,
                include_all=include_all,
                since_hours=since_hours,
                until_hours=until_hours,
                trigger=trigger,
                created_from=created_from,
                created_until=created_until,
                exclude_run_id=exclude_run_id,
            )
        )
    )
    return session.scalar(stmt) or 0


def check_outcome_counts(
    session: Session,
    run_ids: Sequence[uuid.UUID],
    *,
    complete_runs_only: bool = False,
) -> dict[uuid.UUID, tuple[int, int, str | None]]:
    """Per-run ``(checks_total, checks_passed, worst_severity)`` for a set of runs,
    in a single grouped query (no N+1). ``worst_severity`` is the highest of
    warn/fail/critical present, else ``None`` (all passed / only operational).
    """
    histograms = status_histograms(session, run_ids, complete_runs_only=complete_runs_only)
    outcomes = {
        run_id: outcome_from_histogram(by_status) for run_id, by_status in histograms.items()
    }
    # A recorded outcome wins (#2348): the rows behind a derived one shrink when a check is
    # deleted. Only a succeeded run records one, so `complete_runs_only` needs no filter here.
    if run_ids:
        for run_id, total, passed, worst in session.execute(
            select(
                Run.id,
                Run.recorded_checks_total,
                Run.recorded_checks_passed,
                Run.recorded_worst_severity,
            ).where(Run.id.in_(run_ids), Run.recorded_checks_total.is_not(None))
        ):
            outcomes[run_id] = (int(total), int(passed or 0), worst)
    return outcomes


def removed_result_counts(session: Session, run_ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, int]:
    """Per run, how many of the result rows it recorded have since been deleted with their
    check (#2348). Runs with nothing removed, or no recorded outcome, are absent.
    """
    if not run_ids:
        return {}
    present = select(func.count()).where(Result.run_id == Run.id).correlate(Run).scalar_subquery()
    rows = session.execute(
        select(Run.id, Run.recorded_results_total - present).where(
            Run.id.in_(run_ids), Run.recorded_results_total.is_not(None)
        )
    )
    return {run_id: int(removed) for run_id, removed in rows if removed > 0}


def outcome_from_histogram(by_status: Mapping[str, int]) -> tuple[int, int, str | None]:
    """``(checks_total, checks_passed, worst_severity)`` from one run's status histogram."""
    passed = by_status.get("pass", 0)
    total = passed + sum(by_status.get(tier, 0) for tier in SEVERITY_RANK)
    return total, passed, worst_severity(by_status)


def operational_result_flags(
    session: Session, run_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, tuple[bool, bool]]:
    """Per-run ``(has_error, has_skip)`` over its **operational** results (#122)."""
    if not run_ids:
        return {}
    rows = session.execute(
        select(Result.run_id, Result.status)
        .where(Result.run_id.in_(run_ids), Result.status.in_(RESULT_OPERATIONAL_STATUSES))
        .group_by(Result.run_id, Result.status)
    ).all()
    flags: dict[uuid.UUID, tuple[bool, bool]] = {}
    for run_id, status in rows:
        has_error, has_skip = flags.get(run_id, (False, False))
        flags[run_id] = (has_error or status == "error", has_skip or status == "skip")
    return flags


def get_run(session: Session, run_id: uuid.UUID) -> Run | None:
    """Fetch a run by id (no authz — the API layer gates on the run's suite)."""
    return session.get(Run, run_id)


_TERMINAL_STATUSES = frozenset({"succeeded", "failed", "cancelled"})
# Single-sourced complement so a new status can't escape the reaper's net (#309).
_NON_TERMINAL_STATUSES = frozenset(RUN_STATUSES) - _TERMINAL_STATUSES
NON_TERMINAL_STATUSES = _NON_TERMINAL_STATUSES


def results_final(run: Run) -> bool:
    """Whether a run's results can still change — False while it is queued or running."""
    return run.status in _TERMINAL_STATUSES


def still_non_terminal(session: Session, run: Run) -> bool:
    """Re-read ``run`` under a row lock and say whether it is still non-terminal.

    Every transition out of a non-terminal status goes through this first: the caller's copy
    of the run can be stale (a worker may have committed ``succeeded`` since it was loaded), and
    flushing a status from a stale copy would take a succeeded run out of ``succeeded`` — after
    its results were counted in `result_status_hourly`, which would then count a run no reader
    does. The lock also makes a concurrent worker's ``succeeded`` wait for this commit.
    """
    session.refresh(run, with_for_update=True)
    return run.status in _NON_TERMINAL_STATUSES


def begin_run(session: Session, run: Run) -> bool:
    """Move a ``queued`` run to ``running`` (not committed); ``False``, changing nothing, when
    the reaper or a cancel ended it first — a late worker must not take it out of ``failed``.
    """
    session.refresh(run, with_for_update=True)
    if run.status != "queued":
        session.commit()  # releases the row lock
        log.warning("run_not_started_not_queued", run_id=str(run.id), status=run.status)
        return False
    run.status = "running"
    run.started_at = _now()
    run.queued_reason = None
    return True


def cancel_run(session: Session, run: Run) -> bool:
    """Transition a non-terminal run to ``cancelled``; return whether it changed."""
    if run.status in _TERMINAL_STATUSES:
        return False
    if not still_non_terminal(session, run):
        session.commit()  # nothing pending; releases the row lock the re-read took
        return False
    run.status = "cancelled"
    run.finished_at = _now()
    run.queued_reason = None  # only meaningful while queued
    session.commit()
    log.info("run_cancelled", run_id=str(run.id))
    return True


def list_results(session: Session, run_id: uuid.UUID) -> list[Result]:
    """The result rows for a run, ordered by the **check**, not by the result."""
    return list(
        session.scalars(
            select(Result)
            .outerjoin(Check, Check.id == Result.check_id)
            .where(Result.run_id == run_id)
            .order_by(*CHECK_ORDER)
        )
    )


# ── run progress (A1: the poll surface for the live-progress UI) ──────────────


@dataclass(frozen=True)
class CheckProgress:
    """One check's progress within a run. ``status`` is ``None`` when the check has
    no result row — *pending* while the run is active, or *not recorded* for a
    terminal run (a ``failed`` run rolls back and writes no results, so consumers
    must read this together with the run's lifecycle ``status``, not in isolation).
    """

    check_id: uuid.UUID
    name: str
    status: str | None


@dataclass(frozen=True)
class RunProgress:
    """A run's live progress: lifecycle status + per-check resolution + a status
    histogram + how long it has been going, the compact shape the live-progress
    UI polls.
    """

    run: Run
    total_checks: int
    completed_checks: int
    counts: dict[str, int]
    checks: list[CheckProgress]
    #: Ms since start, server-clock (never the browser's — skew renders nonsense, #318);
    #: ``None`` while queued.
    elapsed_ms: int | None
    #: Any unresolved check of a batch-resolving kind (everything but ``comparison``),
    #: so the UI can explain a stalled-looking `0 / N` from the run's composition (#318 G6).
    batched_pending: bool


def runnable_checks(session: Session, suite_id: uuid.UUID) -> list[Check]:
    """The checks a run of this suite executes: every one that is switched on (#2369), and
    never an imported one (ADR 0057), whose result comes from the provider.

    A switched-off check is not part of the run at all. It gets no result row, not even a
    ``skip``: a skip reads as "this data was not verified" on the asset and in the alert,
    which is a verdict about a check nobody asked to run.
    """
    return list(
        session.scalars(
            select(Check).where(
                Check.suite_id == suite_id,
                Check.enabled.is_(True),
                Check.kind != IMPORTED_KIND,
            )
        )
    )


def get_run_progress(session: Session, run: Run) -> RunProgress:
    """Assemble a run's progress from the suite's checks + the run's results."""
    checks = list(
        session.scalars(select(Check).where(Check.suite_id == run.suite_id).order_by(*CHECK_ORDER))
    )
    results = {r.check_id: r for r in list_results(session, run.id)}
    # A switched-off check is not in the run. One that was on when this run took it
    # still has its result here and still belongs to that run's picture.
    checks = [c for c in checks if c.enabled or c.id in results]
    counts: dict[str, int] = dict.fromkeys(RESULT_STATUSES, 0)
    per_check: list[CheckProgress] = []
    completed = 0
    batched_pending = False
    for check in checks:
        result = results.get(check.id)
        status = result.status if result is not None else None
        per_check.append(CheckProgress(check_id=check.id, name=check.name, status=status))
        if status is not None:
            completed += 1
            counts[status] = counts.get(status, 0) + 1
        elif check.kind != COMPARISON_KIND:
            batched_pending = True
    return RunProgress(
        run=run,
        total_checks=len(checks),
        completed_checks=completed,
        counts=counts,
        checks=per_check,
        elapsed_ms=_elapsed_ms(run),
        batched_pending=batched_pending,
    )


def _elapsed_ms(run: Run) -> int | None:
    """Server-measured run duration in ms, or ``None`` while still queued."""
    if run.started_at is None:
        return None
    started = as_utc(run.started_at)
    end = as_utc(run.finished_at) if run.finished_at is not None else _now()
    return max(int((end - started).total_seconds() * 1000), 0)


# ── sample-failures redaction (PII-safe surfacing on the read API) ────────────

# Safe aggregate keys only; everything else is potential PII and masked. Mirrors
# the producer's `gx_runner._SAMPLE_KEYS` — keep in sync or new keys get masked.
_SAMPLE_SAFE_KEYS = frozenset({"unexpected_count", "unexpected_percent"})
# Same sentinel as core.logging._REDACTED; the two redactors stay separate.
_REDACTED_VALUE = REDACTED_MARKER

# `VALUE_SIGNAL_SUMMARY_KEY` (#1230) is shared with the writer via `datasources.base`;
# consumed for classification, then dropped from the redacted output.


def _redact_sample_value(value: Any) -> Any:
    """Mask data values while preserving container shape and dict keys."""
    if isinstance(value, dict):
        return {key: _redact_sample_value(val) for key, val in value.items()}
    if isinstance(value, list):
        return [_redact_sample_value(item) for item in value]
    return _REDACTED_VALUE


# Tag values that HARD-mask a column (#415 level 1 — a floor no override lifts).
_SENSITIVE_TAG_VALUES = frozenset({"sensitive", "pii", "confidential", "restricted", "secret"})


def _tag_value(column: str, tags: Mapping[str, str] | None) -> str:
    """The governance map's verdict for a column, lower-cased, or `""` — the ONE lookup the
    three tag rungs below share, so how a column name is matched can never diverge between them.
    """
    if not tags:
        return ""
    tag = tags.get(column) or tags.get(fold_key(column)) or ""
    return str(tag).strip().lower()


def _tag_sensitive(column: str, tags: Mapping[str, str] | None) -> bool:
    """Level 1 — a datasource governance tag marks the column sensitive (hard floor)."""
    return _tag_value(column, tags) in _SENSITIVE_TAG_VALUES


def _policy_requires_classification(policy: Mapping[str, Any] | None) -> bool:
    """Whether this suite is in **fail-closed** mode (G3 / #433)."""
    return bool(policy and policy.get("require_classification"))


#: Tag values that explicitly clear a column; consulted only in fail-closed mode.
#: `internal` is deliberately absent — a confidentiality level, not a no-PII assertion.
_NON_SENSITIVE_TAG_VALUES = frozenset({"public", "non_sensitive", "nonsensitive"})


def _tag_non_sensitive(column: str, tags: Mapping[str, str] | None) -> bool:
    """Level 1, the allow side — a governance tag explicitly clears the column."""
    return _tag_value(column, tags) in _NON_SENSITIVE_TAG_VALUES


def _detected_sensitive(column: str, tags: Mapping[str, str] | None) -> bool:
    """Level 2 (ADR 0049) — the profiler has detected PII-shaped VALUES in this column and the
    verdict is persisted. Below the warehouse floor and the suite override: `pii_columns`
    masks it regardless, `identifier_column` clears it, and it never satisfies fail-closed
    clearance — the value is deliberately in neither tag set above.
    """
    return _tag_value(column, tags) == DETECTED


def _policy_pii(column: str, policy: Mapping[str, Any] | None) -> bool:
    """Level 3 — the suite override explicitly lists the column as PII."""
    if not policy:
        return False
    listed = {str(c).strip().lower() for c in (policy.get("pii_columns") or [])}
    return column.strip().lower() in listed


def _policy_identifier(column: str, policy: Mapping[str, Any] | None) -> bool:
    """Level 3 — the suite override names the column as the shown identifier."""
    if not policy:
        return False
    ident = policy.get("identifier_column")
    return bool(ident) and str(ident).strip().lower() == column.strip().lower()


# Which rung of the ladder masked a column (#2255) — a closed vocabulary, reported beside
# `redacted_columns` on every surface that shows the list. Ordered as the ladder consults them.
RedactionReason = Literal[
    "own_tag",  # the column's own warehouse classification (G3 floor)
    "inherited_tag",  # `sensitive` inherited through recorded column lineage (#1710)
    "policy",  # the suite's `pii_columns`
    "unclassified",  # fail-closed mode (`require_classification`) and nothing cleared it
    "detected",  # the profiler found PII-shaped values at profile time (ADR 0049)
    "classifier",  # the read-time name / value heuristic affirmatively says PII
    "default_mask",  # an incidental column nobody classified — precautionary (#415)
]
REDACTION_REASONS: tuple[RedactionReason, ...] = get_args(RedactionReason)


def _tag_mask_reason(column: str, tags: Mapping[str, str] | None) -> RedactionReason | None:
    """Level 1 as a reason: `own_tag` / `inherited_tag` when the tag masks, else `None`."""
    if not _tag_sensitive(column, tags):
        return None
    return "inherited_tag" if fold_key(column) in inherited_tag_columns(tags) else "own_tag"


def _floor_mask_reason(
    column: str, policy: Mapping[str, Any] | None, tags: Mapping[str, str] | None
) -> RedactionReason | None:
    """The two rungs no override lifts, in order: the governance tag, then `pii_columns`."""
    return _tag_mask_reason(column, tags) or ("policy" if _policy_pii(column, policy) else None)


def _known_sensitive_reason(
    column: str,
    values: Sequence[Any],
    policy: Mapping[str, Any] | None,
    tags: Mapping[str, str] | None,
    *,
    value_signal_summary: Mapping[str, Any] | None = None,
) -> RedactionReason | None:
    """`_known_sensitive`, answering WHICH rung decided; `None` means not known sensitive."""
    floor = _floor_mask_reason(column, policy, tags)
    if floor is not None:
        return floor
    if _policy_requires_classification(policy):
        # Fail-closed (G3): "known sensitive" becomes "not known SAFE".
        cleared = _tag_non_sensitive(column, tags) or _policy_identifier(column, policy)
        if not cleared:
            return "unclassified"
        if is_sensitive(column, values, value_signal_summary=value_signal_summary):
            return "classifier"
        return None
    # A persisted profiler detection masks unless the operator named THIS column as the shown
    # identifier — on a datasource with no warehouse tag that is a false positive's only exit.
    if _detected_sensitive(column, tags) and not _policy_identifier(column, policy):
        return "detected"
    if is_sensitive(column, values, value_signal_summary=value_signal_summary):
        return "classifier"
    return None


def _known_sensitive(
    column: str,
    values: Sequence[Any],
    policy: Mapping[str, Any] | None,
    tags: Mapping[str, str] | None,
    *,
    value_signal_summary: Mapping[str, Any] | None = None,
) -> bool:
    """Whether a column is **known** sensitive — a governance tag (floor), an explicit
    override, or an *affirmative* name/value PII signal (not the conservative default).
    Gates the **tested** and **identifier** columns: those are shown *unless* known
    sensitive (seeing the failing value / locating the row is the point).
    """
    return (
        _known_sensitive_reason(
            column, values, policy, tags, value_signal_summary=value_signal_summary
        )
        is not None
    )


def _incidental_mask_reason(
    column: str,
    values: Sequence[Any],
    policy: Mapping[str, Any] | None,
    tags: Mapping[str, str] | None,
    *,
    value_signal_summary: Mapping[str, Any] | None = None,
) -> RedactionReason | None:
    """`_may_show_incidental`, answering WHICH rung masked; `None` means the column may show."""
    floor = _floor_mask_reason(column, policy, tags)
    if floor is not None:
        return floor
    if _policy_requires_classification(policy):
        # Fail-closed (G3): shown only on explicit clearance AND nothing affirmatively
        # sensitive — dropping either half breaks or LOOSENS the mode.
        if not (_tag_non_sensitive(column, tags) or _policy_identifier(column, policy)):
            return "unclassified"
        if is_sensitive(column, values, value_signal_summary=value_signal_summary):
            return "classifier"
        return None
    if _policy_identifier(column, policy):
        if is_sensitive(column, values, value_signal_summary=value_signal_summary):
            return "classifier"
        return None
    if _detected_sensitive(column, tags):
        return "detected"
    # One classifier pass: PII either from an affirmative signal (`classifier`) or because the
    # column could not be placed at all — the precautionary default mask (#415).
    verdict, affirmative = classify_column_with_basis(
        column, list(values), value_signal_summary=value_signal_summary
    )
    if verdict is not ColumnClass.PII:
        return None
    return "classifier" if affirmative else "default_mask"


def _may_show_incidental(
    column: str,
    values: Sequence[Any],
    policy: Mapping[str, Any] | None,
    tags: Mapping[str, str] | None,
    *,
    value_signal_summary: Mapping[str, Any] | None = None,
) -> bool:
    """Whether an *incidental* column (not the tested / identifier one) may be shown: only when
    it's affirmatively an IDENTIFIER or SAFE value — everything else default-masks (#415), so
    security can't regress.
    """
    return (
        _incidental_mask_reason(
            column, values, policy, tags, value_signal_summary=value_signal_summary
        )
        is None
    )


def value_signal_decides(
    column: str, policy: Mapping[str, Any] | None, tags: Mapping[str, str] | None
) -> bool:
    """Whether a column's failing-row VALUES can change its masking — the negation of every
    rung that decides without them: a sensitive tag or `pii_columns` (masked), a PII-shaped
    name (masked by `is_sensitive` either way), a persisted profiler detection the operator has
    not overridden with `identifier_column` (masked, ADR 0049), or fail-closed mode without
    clearance (masked).
    Mirrors `_known_sensitive` / `_may_show_incidental`, which share those rungs; the SQL lanes
    pay for a population sample only when this is True (#2014).
    """
    if _tag_sensitive(column, tags) or _policy_pii(column, policy):
        return False
    if is_sensitive(column, ()):
        return False
    if _detected_sensitive(column, tags) and not _policy_identifier(column, policy):
        return False
    if _policy_requires_classification(policy):
        return _tag_non_sensitive(column, tags) or _policy_identifier(column, policy)
    return True


def build_value_signal_gate(
    policy: Mapping[str, Any] | None, tags: Mapping[str, str] | None
) -> ValueSignalGate:
    """`value_signal_decides` bound to a run's capture-time policy and warehouse tags."""
    policy_snapshot = copy.deepcopy(dict(policy or {}))
    tags_snapshot = copy_tags(tags)

    def gate(column: str) -> bool:
        return value_signal_decides(column, policy_snapshot, tags_snapshot)

    return gate


def _values_by_column(rows: Sequence[Any]) -> dict[str, list[Any]]:
    """Gather each column's values across the sampled failing rows, so the classifier's
    value signal (emails, id-shape) sees the whole column, not one cell.
    """
    out: dict[str, list[Any]] = defaultdict(list)
    for row in rows:
        if isinstance(row, dict):
            for col, val in row.items():
                out[str(col)].append(val)
    return dict(out)


# Redaction summary surfaced beside `sample_failures` (#424/#415); `zero_sample` (#1873)
# distinguishes a null sample SUPPRESSED by zero-sample mode (#1676) from one that was
# genuinely empty — both read `null` on the wire otherwise.
RedactionState = Literal["full", "partial", "none", "zero_sample"]


@dataclass
class _RedactionTracker:
    """Accumulates per-column show/mask decisions across one `redact_sample_failures`
    call, so the caller can report an honest summary instead of re-sniffing the
    redacted output for the `"<redacted>"` sentinel (fragile — a genuine cell value
    equal to the sentinel would misreport, and it can't see counts).
    """

    column_state: dict[str, bool] = field(default_factory=dict)
    column_reason: dict[str, RedactionReason] = field(default_factory=dict)
    anonymous_masked: bool = False

    def record(
        self, column: str | None, shown: bool, reason: RedactionReason | None = None
    ) -> None:
        if column:
            self.column_state[column] = self.column_state.get(column, False) or shown
            if not shown and reason is not None:
                # A comparison sample runs the ladder per bucket, so one column can get two
                # reasons (opaque values in one bucket, emails in another). Keep the strongest —
                # earliest on the ladder — so an affirmative verdict is never reported as the
                # precautionary `default_mask`.
                held = self.column_reason.get(column)
                if held is None or REDACTION_REASONS.index(reason) < REDACTION_REASONS.index(held):
                    self.column_reason[column] = reason
        elif not shown:
            self.anonymous_masked = True

    def summary(self) -> tuple[RedactionState | None, list[str]]:
        """`(state, redacted_columns)`. ``state`` is ``None`` when nothing data-bearing was seen
        (e.g. only aggregate counts, or an empty sample) — there is nothing true to claim either
        way, so the caller should omit any redaction label rather than guess.
        ``redacted_columns`` lists columns that were masked everywhere they appeared (never
        shown).
        """
        shown_any = any(self.column_state.values())
        masked_any = any(not shown for shown in self.column_state.values()) or self.anonymous_masked
        redacted_columns = sorted(name for name, shown in self.column_state.items() if not shown)
        if not shown_any and not masked_any:
            return None, []
        if masked_any and not shown_any:
            return "full", redacted_columns
        if shown_any and not masked_any:
            return "none", redacted_columns
        return "partial", redacted_columns

    def reasons(self) -> dict[str, RedactionReason]:
        """Why each entry of ``redacted_columns`` was masked (#2255) — the same key set, every
        time. A masked column with no recorded rung is a bug: it is logged and left OUT of the
        map rather than labelled ``default_mask``, which would assert "never classified" about a
        column that may well have been (a confident wrong answer)."""
        out: dict[str, RedactionReason] = {}
        for name, shown in sorted(self.column_state.items()):
            if shown:
                continue
            reason = self.column_reason.get(name)
            if reason is None:
                log.error("redaction_reason_missing", column_count=1)
                continue
            out[name] = reason
        return out


def _displayed_sample_key(sample: Mapping[str, Any]) -> str | None:
    """Which failing-row list a viewer actually sees, or ``None`` if neither renders."""
    index_rows = sample.get("unexpected_index_list")
    if isinstance(index_rows, list):
        index_rows = index_rows[:SAMPLE_ROW_CAP]
    if isinstance(index_rows, list) and index_rows and all(isinstance(r, dict) for r in index_rows):
        return "unexpected_index_list"
    if isinstance(sample.get("partial_unexpected_list"), list):
        return "partial_unexpected_list"
    return None


def _redact_row(
    row: Any,
    *,
    tested_column: str | None,
    policy: Mapping[str, Any] | None,
    tags: Mapping[str, str] | None,
    values_by_column: Mapping[str, list[Any]],
    summary_by_column: Mapping[str, Mapping[str, Any]] | None = None,
    tracker: _RedactionTracker | None = None,
) -> Any:
    """Mask a failing-row dict per column: the tested column shows unless *known*
    sensitive; every other column shows only if affirmatively identifier/safe
    (default-mask). Non-dict rows fall back to full masking.
    """
    if not isinstance(row, dict):
        if tracker is not None:
            # A malformed row shape is still a real mask — count it anonymously (#1115).
            tracker.record(None, False)
        return _redact_sample_value(row)
    # Case-insensitive match: GX returns the warehouse's casing (Snowflake upper-cases).
    tested = (tested_column or "").strip().lower()
    out: dict[Any, Any] = {}
    for col, val in row.items():
        name = str(col)
        vals = values_by_column.get(name, [val])
        col_summary = (summary_by_column or {}).get(name)
        if tested and name.strip().lower() == tested:
            reason = _known_sensitive_reason(
                name, vals, policy, tags, value_signal_summary=col_summary
            )
        else:
            reason = _incidental_mask_reason(
                name, vals, policy, tags, value_signal_summary=col_summary
            )
        show = reason is None
        out[col] = val if show else _redact_sample_value(val)
        if tracker is not None:
            tracker.record(name, show, reason)
    return out


# Two interchangeable renderings of the same failing rows (#1190/#1197).
_FAILING_ROW_LIST_KEYS = frozenset({"unexpected_index_list", "partial_unexpected_list"})

# Comparison sample buckets (ADR 0015 §4 — written by `comparison_run`).
_COMPARISON_SAMPLE_KEYS = frozenset({"mismatched", "additional_in_source", "additional_in_target"})


def _strip_side_suffix(name: str) -> str:
    """`<col>_src` / `<col>_tgt` → `<col>` for policy/classifier matching."""
    for suffix in ("_src", "_tgt"):
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def _redact_comparison_row(
    row: Any,
    *,
    policy: Mapping[str, Any] | None,
    tags: Mapping[str, str] | None,
    values_by_column: Mapping[str, list[Any]],
    tracker: _RedactionTracker | None = None,
) -> Any:
    """Per-column masking for a comparison sample row, matching policy and classifier on the
    suffix-stripped column name (both sides of a PII column mask together; the join-key columns
    are unsuffixed and match directly).
    """
    if not isinstance(row, dict):
        if tracker is not None:
            # A malformed row shape is still a real mask — count it anonymously (#1115).
            tracker.record(None, False)
        return _redact_sample_value(row)
    out: dict[Any, Any] = {}
    for col, val in row.items():
        raw = str(col)
        name = _strip_side_suffix(raw)
        vals = values_by_column.get(raw, [val])
        # The suffixed raw name first (a tag or policy entry naming `email_src` itself), then the
        # stripped name through the whole incidental ladder.
        reason = _floor_mask_reason(raw, policy, tags) or _incidental_mask_reason(
            name, vals, policy, tags
        )
        show = reason is None
        out[col] = val if show else _redact_sample_value(val)
        if tracker is not None:
            tracker.record(raw, show, reason)
    return out


def resolve_asset(session: Session, suite: Any, run: Any = None) -> Asset | None:
    """The asset a run/suite targets — the run's own asset when set (the target it
    actually ran against), else the suite's configured asset. The one canonical
    precedence rule; callers needing more than just the column tags (e.g. the
    asset's owner) should use this rather than re-deriving it (#1419/#1479's
    "third spelling of the governance floor" shape).
    """
    asset_id = getattr(run, "asset_id", None) or getattr(suite, "asset_id", None)
    return session.get(Asset, asset_id) if asset_id is not None else None


def asset_column_tags(session: Session, suite: Any, run: Any = None) -> dict[str, str] | None:
    """The warehouse's own column classifications for a suite's asset (G3), plus ``sensitive``
    inherited through recorded column lineage (#1710 — additive-only)."""
    from backend.app.services.column_tags import effective_column_tags

    return effective_column_tags(session, resolve_asset(session, suite, run))


def _versions_by_check(
    session: Session, check_ids: set[uuid.UUID]
) -> dict[uuid.UUID, list[CheckVersion]]:
    versions_by_check: dict[uuid.UUID, list[CheckVersion]] = defaultdict(list)
    if check_ids:
        for version in session.scalars(
            select(CheckVersion)
            .where(CheckVersion.check_id.in_(check_ids))
            .order_by(CheckVersion.check_id, CheckVersion.created_at)
        ):
            versions_by_check[version.check_id].append(version)
    return versions_by_check


def _effective_version(versions: list[CheckVersion] | None, at: datetime) -> CheckVersion | None:
    if not versions:
        return None
    # Last version at-or-before `at`; if all are after (clock skew), the earliest
    # beats the live check as an approximation of history.
    effective = versions[0]
    for version in versions:
        if version.created_at <= at:
            effective = version
        else:
            break
    return effective


#: `version`: a `check_versions` row in effect at the instant. `later_version`: every version
#: row postdates the instant (clock skew between the result and the first snapshot), so the
#: EARLIEST one stands in — it may not be what evaluated the result. `live`: no version row at
#: all, so the check's CURRENT row stands in and may postdate the result. A reader must name
#: the last two rather than present them as history.
CheckAsOfSource = Literal["version", "later_version", "live"]


@dataclass(frozen=True)
class CheckAsOf:
    """A check's editable identity as it WAS at one instant — every field a
    `CheckVersion` snapshots, so a result is never relabelled by a later edit
    (#1489). Resolved from `check_versions`; a check with no version row (or none
    at all) falls back to its live state.
    """

    name: str | None
    kind: str | None
    engine: str
    expectation_type: str | None
    dimension: str | None
    column: str | None
    #: Where the snapshot came from (#1613) — see `CheckAsOfSource`; None = unknown check.
    resolved_from: CheckAsOfSource | None = None
    #: An `aggregate` check's configured function (`min`, `max`, …), else None (#2240).
    aggregate: str | None = None

    @property
    def context(self) -> tuple[str | None, str | None]:
        """The `(tested_column, expectation_type)` pair the redactors take."""
        return self.column, self.expectation_type


_UNKNOWN_CHECK = CheckAsOf(None, None, GX_ENGINE, None, None, None)


def _config_aggregate(config: Mapping[str, Any] | None) -> str | None:
    value = config.get("aggregate") if isinstance(config, Mapping) else None
    return value if isinstance(value, str) else None


def historical_check_snapshots_at[K: Hashable](
    session: Session,
    subjects: Mapping[K, tuple[uuid.UUID | None, datetime]],
    checks: Mapping[uuid.UUID, Check],
) -> dict[K, CheckAsOf]:
    """`CheckAsOf` per subject key, each resolved as of its own `(check_id, at)` — the
    ONE as-of resolver; every narrower reading (column + type, engine, kind) projects
    from it. Keyed generically so stored snapshots that keep no `Result` row, e.g. an
    incident's evidence at its `last_seen_at` (#1809), resolve the same way.
    """
    check_ids = {check_id for check_id, _at in subjects.values() if check_id is not None}
    versions_by_check = _versions_by_check(session, check_ids)

    def _resolve(check_id: uuid.UUID | None, at: datetime) -> CheckAsOf:
        if check_id is None:
            return _UNKNOWN_CHECK
        effective = _effective_version(versions_by_check.get(check_id), at)
        source: CheckVersion | Check | None = (
            effective if effective is not None else checks.get(check_id)
        )
        if source is None:
            return _UNKNOWN_CHECK
        resolved_from: CheckAsOfSource
        if effective is None:
            resolved_from = "live"
        elif effective.created_at > at:
            resolved_from = "later_version"
        else:
            resolved_from = "version"
        return CheckAsOf(
            name=source.name,
            kind=source.kind,
            engine=source.engine or GX_ENGINE,
            expectation_type=source.expectation_type,
            dimension=source.dimension,
            column=source.config.get("column"),
            resolved_from=resolved_from,
            aggregate=_config_aggregate(source.config),
        )

    return {key: _resolve(check_id, at) for key, (check_id, at) in subjects.items()}


def historical_check_snapshots(
    session: Session,
    results: Sequence[Result],
    checks: Mapping[uuid.UUID, Check],
) -> dict[uuid.UUID, CheckAsOf]:
    """Per-**result** `CheckAsOf`, each as of WHEN that result was written."""
    return historical_check_snapshots_at(
        session, {r.id: (r.check_id, r.created_at) for r in results}, checks
    )


def historical_check_context_at[K: Hashable](
    session: Session,
    subjects: Mapping[K, tuple[uuid.UUID | None, datetime]],
    checks: Mapping[uuid.UUID, Check],
) -> dict[K, tuple[str | None, str | None]]:
    """`(tested_column, expectation_type)` per subject key — a projection of
    `historical_check_snapshots_at`.
    """
    snapshots = historical_check_snapshots_at(session, subjects, checks)
    return {key: snap.context for key, snap in snapshots.items()}


def historical_check_context(
    session: Session,
    results: Sequence[Result],
    checks: Mapping[uuid.UUID, Check],
) -> dict[uuid.UUID, tuple[str | None, str | None]]:
    """Per-**result** `(tested_column, expectation_type)`, resolved as of WHEN that
    result was written — not the check's CURRENT state (#1489).
    """
    snapshots = historical_check_snapshots(session, results, checks)
    return {r_id: snap.context for r_id, snap in snapshots.items()}


def historical_check_engine(
    session: Session,
    results: Sequence[Result],
    checks: Mapping[uuid.UUID, Check],
) -> dict[uuid.UUID, str]:
    """Per-**result** `engine` (ADR 0036) as of WHEN that result was written — a check
    re-pointed gx<->dmf after a run must not have its old results' `engine` reported
    as the check's current one (#1869 review).
    """
    snapshots = historical_check_snapshots(session, results, checks)
    return {r_id: snap.engine for r_id, snap in snapshots.items()}


def historical_check_kind(
    session: Session,
    results: Sequence[Result],
    checks: Mapping[uuid.UUID, Check],
) -> dict[uuid.UUID, str | None]:
    """Per-**result** `kind` as of WHEN that result was written. `CheckVersion.kind`
    is immutable in today's editor but snapshotted anyway (see the model) so a stale
    result is never re-labeled by a later edit (#1880 review).
    """
    snapshots = historical_check_snapshots(session, results, checks)
    return {r_id: snap.kind for r_id, snap in snapshots.items()}


# Expectation types whose scalar `observed_value` is a literal cell, not a computed statistic
# (#1486).
_CELL_SCALAR_EXPECTATION_TYPES = frozenset(
    {
        "expect_column_max_to_be_between",
        "expect_column_min_to_be_between",
    }
)
_AGGREGATE_EXPECTATION_TYPE = monitor_expectation_type(AGGREGATE)


def is_cell_scalar(expectation_type: str | None, observed: Mapping[str, Any] | None) -> bool:
    """Whether a scalar `observed_value` is one literal cell: GX's min/max expectations, and an
    `aggregate` monitor measuring MIN or MAX (its `observed_value` names which).
    """
    if expectation_type in _CELL_SCALAR_EXPECTATION_TYPES:
        return True
    return (
        expectation_type == _AGGREGATE_EXPECTATION_TYPE
        and observed is not None
        and observed.get("aggregate") in AGGREGATE_CELL_VALUES
    )


def metric_is_cell(
    expectation_type: str | None,
    *,
    aggregate: str | None = None,
    observed: Mapping[str, Any] | None = None,
    expected: Mapping[str, Any] | None = None,
) -> bool:
    """Whether a result's `metric_value` is one literal cell of the tested column (#2240): an
    `aggregate` monitor measuring MIN or MAX. Every source that names the function is consulted
    — the check as of the result (`aggregate`) and the result's own `observed_value` /
    `expected_value` — and any one of them saying min/max is enough; an aggregate result that
    nothing names fails closed. GX's own min/max expectations never put the cell in
    `metric_value`, which holds their unexpected percent.
    """
    docs = [doc for doc in (observed, expected) if isinstance(doc, Mapping)]
    if expectation_type is None:
        if not any(doc.get("monitor") == AGGREGATE or "aggregate" in doc for doc in docs):
            return False
    elif expectation_type != _AGGREGATE_EXPECTATION_TYPE:
        return False
    named = [aggregate, *(doc.get("aggregate") for doc in docs)]
    known = [name for name in named if name is not None]
    return not known or any(name in AGGREGATE_CELL_VALUES for name in known)


def metric_value_redaction(
    metric_value: Any,
    *,
    tested_column: str | None,
    expectation_type: str | None,
    policy: Mapping[str, Any] | None,
    tags: Mapping[str, str] | None,
    aggregate: str | None = None,
    observed: Mapping[str, Any] | None = None,
    expected: Mapping[str, Any] | None = None,
) -> RedactionReason | None:
    """Why a result's `metric_value` must be withheld, or None when it may be shown (#2240).

    Only a cell-valued metric (`metric_is_cell`) is ever withheld, and then on exactly the
    ladder `redact_observed_value` applies to the same value under `observed_value`, so the two
    fields always agree. A cell with no tested column fails closed (`default_mask`).
    """
    if metric_value is None:
        return None
    if not metric_is_cell(
        expectation_type, aggregate=aggregate, observed=observed, expected=expected
    ):
        return None
    if not tested_column:
        return "default_mask"
    value = float(metric_value) if isinstance(metric_value, Decimal) else metric_value
    return _known_sensitive_reason(tested_column, [value], policy, tags)


class RedactedMetric(NamedTuple):
    """A `metric_value` as a read surface may emit it: `value` is None whenever `redaction`
    names why it was withheld."""

    value: Any
    redaction: RedactionReason | None


def redact_metric_value(
    metric_value: Any,
    *,
    as_of: CheckAsOf,
    policy: Mapping[str, Any] | None,
    tags: Mapping[str, str] | None,
    observed: Mapping[str, Any] | None = None,
    expected: Mapping[str, Any] | None = None,
) -> RedactedMetric:
    """`metric_value` for a read surface, masked per `metric_value_redaction` against the check
    as of the result (`historical_check_snapshots`) — the ONE helper every surface that emits a
    result's metric goes through."""
    reason = metric_value_redaction(
        metric_value,
        tested_column=as_of.column,
        expectation_type=as_of.expectation_type,
        aggregate=as_of.aggregate,
        observed=observed,
        expected=expected,
        policy=policy,
        tags=tags,
    )
    return RedactedMetric(None if reason else metric_value, reason)


def _strip_row_level_observed_value(
    observed: dict[str, Any] | None, *, expectation_type: str | None
) -> dict[str, Any] | None:
    """Zero-sample mode (#1676): drop `observed_value`'s inner value when it is itself
    row-level data — a list of real column values (set/distinct-value expectations), or a
    literal cell (`_CELL_SCALAR_EXPECTATION_TYPES`) — rather than a computed aggregate.

    Mirrors the read-time ladder's own classification (`redact_observed_value`) but applies
    UNCONDITIONALLY, not gated by column policy/tags: zero-sample mode's whole point is not
    persisting the value at all, not persisting it and masking it on read.
    """
    if not isinstance(observed, dict) or "observed_value" not in observed:
        return observed
    value = observed["observed_value"]
    row_level = isinstance(value, list) or is_cell_scalar(expectation_type, observed)
    if not row_level:
        return observed
    return {key: val for key, val in observed.items() if key != "observed_value"}


def observed_value_exposes_cells(
    redacted: dict[str, Any] | None,
    *,
    expectation_type: str | None = None,
) -> bool:
    """Whether a **redacted** `observed_value` still carries raw cell values."""
    if not isinstance(redacted, dict):
        return False
    values = redacted.get("observed_value")
    if isinstance(values, list) and any(v != _REDACTED_VALUE for v in values):
        return True
    if (
        is_cell_scalar(expectation_type, redacted)
        and values is not None
        and values != _REDACTED_VALUE
    ):
        return True
    unparsed = redacted.get("unparsed_value")
    return unparsed is not None and unparsed != _REDACTED_VALUE


def _columnless_scalar_shows(
    value: Any,
    policy: Mapping[str, Any] | None,
    tags: Mapping[str, str] | None,
    *,
    expectation_type: str | None,
) -> bool:
    """Whether a scalar `observed_value` with NO tested column may show (#1793).

    With no column nothing a tag or policy can clear it: it shows only when the producing
    type makes it a statistic (row / unexpected-row count), not a cell
    (`_CELL_SCALAR_EXPECTATION_TYPES`); an unknown type fails closed like the list branch.
    The ladder still runs under an empty name so the value-shape signal and fail-closed
    mode (G3) apply rather than being short-circuited.
    """
    if expectation_type is None or expectation_type in _CELL_SCALAR_EXPECTATION_TYPES:
        return False
    return not _known_sensitive("", [value], policy, tags)


def redact_observed_value(
    observed: dict[str, Any] | None,
    *,
    tested_column: str | None = None,
    policy: dict[str, Any] | None = None,
    tags: Mapping[str, str] | None = None,
    expectation_type: str | None = None,
) -> dict[str, Any] | None:
    """Redact a result's `observed_value` for the read API (#989, #1229).

    `expectation_type` is what lets a column-less scalar be shown at all (#1793) —
    pass it whenever the caller knows it.
    """
    if not observed:
        return observed
    error = observed.get("error")
    if isinstance(error, str):
        observed = {**observed, "error": strip_statement_echo(error)}
    if "unparsed_value" in observed:
        column = str(observed.get("column") or "")
        value = observed.get("unparsed_value")
        show = bool(column) and not _known_sensitive(column, [value], policy, tags)
        return {**observed, "unparsed_value": value if show else _redact_sample_value(value)}
    if "observed_value" not in observed:
        return observed
    raw_observed_value = observed["observed_value"]
    if isinstance(raw_observed_value, list):
        show = tested_column is not None and not _known_sensitive(
            tested_column, raw_observed_value, policy, tags
        )
        capped = raw_observed_value[:SAMPLE_ROW_CAP]
        return {**observed, "observed_value": capped if show else _redact_sample_value(capped)}
    if tested_column is not None:
        show = not _known_sensitive(tested_column, [raw_observed_value], policy, tags)
    else:
        show = _columnless_scalar_shows(
            raw_observed_value, policy, tags, expectation_type=expectation_type
        )
    if show:
        return observed
    return {**observed, "observed_value": _redact_sample_value(raw_observed_value)}


def redact_sample_failures(
    sample: dict[str, Any] | None,
    *,
    tested_column: str | None = None,
    policy: dict[str, Any] | None = None,
    tags: Mapping[str, str] | None = None,
    tracker: _RedactionTracker | None = None,
) -> dict[str, Any] | None:
    """Redact a result's `sample_failures` for safe surfacing on the read API."""
    if not sample:
        return None
    index_rows = sample.get("unexpected_index_list")
    index_vbc = _values_by_column(index_rows) if isinstance(index_rows, list) else {}
    # Capture-time full-population summary (#1230); absent on old rows → classifier
    # falls back to capped values.
    raw_summary = sample.get(VALUE_SIGNAL_SUMMARY_KEY)
    summary_by_column = raw_summary if isinstance(raw_summary, dict) else None
    # Only the displayed list feeds the tracker (#1197); redaction still runs over BOTH.
    displayed_key = _displayed_sample_key(sample)
    out: dict[str, Any] = {}
    for key, raw_value in sample.items():
        if key in (VALUE_SIGNAL_SUMMARY_KEY, VALUE_SIGNAL_STATUS_KEY):
            # Internal metadata (#1230/#2014): consumed above, never re-emitted or tracked.
            continue
        # Tracker suppressed on the losing list so `summary()` describes the table on
        # screen (#1197); comparison buckets render together, so they always accumulate.
        key_tracker = (
            None
            if displayed_key is not None and key in _FAILING_ROW_LIST_KEYS and key != displayed_key
            else tracker
        )
        # Sample bound re-applied at READ time (#1196) so pre-cap rows are corrected free.
        value = raw_value[:SAMPLE_ROW_CAP] if isinstance(raw_value, list) else raw_value
        if _is_safe_summary(key, value):
            out[key] = value
        elif key == "unexpected_index_list" and isinstance(value, list):
            out[key] = [
                _redact_row(
                    row,
                    tested_column=tested_column,
                    policy=policy,
                    tags=tags,
                    values_by_column=index_vbc,
                    summary_by_column=summary_by_column,
                    tracker=key_tracker,
                )
                for row in value
            ]
        elif key == "partial_unexpected_list" and isinstance(raw_value, list):
            if raw_value and all(isinstance(v, dict) for v in raw_value):
                vbc = _values_by_column(raw_value)
                out[key] = [
                    _redact_row(
                        row,
                        tested_column=tested_column,
                        policy=policy,
                        tags=tags,
                        values_by_column=vbc,
                        # Sibling-list summary is valid evidence here too — without it a
                        # PII column reappears unmasked through the sibling field (#1230).
                        summary_by_column=summary_by_column,
                        tracker=key_tracker,
                    )
                    for row in value
                ]
            else:
                reason: RedactionReason | None = (
                    _known_sensitive_reason(
                        tested_column,
                        raw_value,
                        policy,
                        tags,
                        value_signal_summary=(summary_by_column or {}).get(tested_column),
                    )
                    if tested_column is not None
                    else None
                )
                if tested_column is not None and reason is None:
                    out[key] = value  # the tested column's failing values — surfaced
                    if key_tracker is not None:
                        key_tracker.record(tested_column, True)
                else:
                    out[key] = _redact_sample_value(value)
                    if key_tracker is not None:
                        key_tracker.record(tested_column, False, reason)
        elif key in _COMPARISON_SAMPLE_KEYS and isinstance(value, list):
            # Comparison buckets (ADR 0015, #794): match on the SUFFIX-STRIPPED name so
            # `pii_columns: email` masks both `_src`/`_tgt` sides.
            vbc = _values_by_column(raw_value)
            out[key] = [
                _redact_comparison_row(
                    row, policy=policy, tags=tags, values_by_column=vbc, tracker=tracker
                )
                for row in value
            ]
        else:
            # Unrecognized keys default-mask and register anonymously (#1115) so the
            # summary can't under-report.
            out[key] = _redact_sample_value(value)
            if tracker is not None:
                tracker.record(None, False)
    return out


# Result statuses whose outcome can carry a violating-row sample at all — `pass`/`skip`
# never do. `error` is deliberately excluded too: `_build_result` nulls `sample_failures`
# for EVERY errored outcome unconditionally (see above), so an errored result's null
# sample is never caused by zero-sample mode and must not be reported as such (#1880
# review).
_ZERO_SAMPLE_ELIGIBLE_STATUSES = frozenset(FAILING_TIERS)

# Check kinds that produce row-level content when they fail. The scalar monitor kinds
# (freshness/volume/schema_drift/anomaly) compute a single number and structurally
# never had a sample to suppress.
_ZERO_SAMPLE_ELIGIBLE_KINDS = frozenset({_EXPECTATION_KIND, COMPARISON_KIND})


def zero_sample_suppressed(
    *, status: str, check_kind: str | None, engine: str, zero_sample_mode: bool
) -> bool:
    """Whether a null `sample_failures` on this result is zero-sample-mode
    suppression (#1676) rather than genuinely having had nothing to redact (#1873).

    Folds the privacy-mode gate in here rather than leaving it to callers (#1880
    review — two call sites had each spelled out the same `and`, which is exactly
    the kind of duplicated security-relevant gate that silently drifts).
    `zero_sample_mode` is the EFFECTIVE value from
    `privacy_settings_service.zero_sample_mode`, resolved once per request or task
    by the caller (#1887) — it is a required argument so a new call site cannot
    quietly omit the gate.

    `engine` must be the check's engine AS OF this result (`historical_check_engine`),
    not its live value: a `dmf`-engine check (ADR 0036) is a pure scalar metric and
    `_build_result` never routes it through the sample-persisting path at all, with or
    without zero-sample mode on, so it is excluded here for the same structural reason
    as the scalar monitor kinds above (#1880 review).
    """
    return (
        zero_sample_mode
        and status in _ZERO_SAMPLE_ELIGIBLE_STATUSES
        and check_kind in _ZERO_SAMPLE_ELIGIBLE_KINDS
        and engine == GX_ENGINE
    )


class RedactedSample(NamedTuple):
    """`redact_sample_failures_with_state`'s answer: the masked sample, how much was masked,
    which columns, and why each one was (#2255 — same keys as `redacted_columns`)."""

    sample: dict[str, Any] | None
    state: RedactionState | None
    redacted_columns: list[str]
    redaction_reasons: dict[str, RedactionReason]


def redact_sample_failures_with_state(
    sample: dict[str, Any] | None,
    *,
    tested_column: str | None = None,
    policy: dict[str, Any] | None = None,
    tags: Mapping[str, str] | None = None,
    zero_sample: bool = False,
) -> RedactedSample:
    """`redact_sample_failures` plus an honest redaction summary (#424).

    `zero_sample=True` (from `zero_sample_suppressed`) reports `"zero_sample"` for a
    null sample instead of `None` — a suppressed sample must not read the same as a
    check that never had one.
    """
    if sample is None and zero_sample:
        return RedactedSample(None, "zero_sample", [], {})
    tracker = _RedactionTracker()
    redacted = redact_sample_failures(
        sample, tested_column=tested_column, policy=policy, tags=tags, tracker=tracker
    )
    state, redacted_columns = tracker.summary()
    return RedactedSample(redacted, state, redacted_columns, tracker.reasons())


def _is_safe_summary(key: str, value: Any) -> bool:
    """A passthrough-safe aggregate: an allowlisted key whose value is a plain
    number (``bool`` excluded — it's an ``int`` subclass but not a count).
    """
    return (
        key in _SAMPLE_SAFE_KEYS and isinstance(value, (int, float)) and not isinstance(value, bool)
    )


# ── retention sweep (configurable PII purge of old result samples) ────────────


def _purge_column(
    session: Session,
    *,
    cutoff: datetime,
    extra_where: Sequence[Any],
    values: dict[str, Any],
    chunk_size: int = CHUNK_SIZE,
    on_batch: Callable[[int], None] | None = None,
) -> int:
    """Chunked UPDATEs against `results`, scoped to `created_at < cutoff` plus the caller's own
    column-specific guard (#1253 — shared by both halves of `purge_expired_sample_failures` so
    the two purges stay mechanically identical).
    """

    return chunked_dml(
        session,
        lambda: purge_statement(
            cutoff=cutoff, extra_where=extra_where, values=values, chunk_size=chunk_size
        ),
        chunk_size=chunk_size,
        on_batch=on_batch,
    )


def purge_statement(
    *, cutoff: datetime, extra_where: Sequence[Any], values: dict[str, Any], chunk_size: int
) -> Any:
    """One chunk of a retention sweep: the oldest ``chunk_size`` matching results, updated."""
    candidate_chunk = (
        select(Result.id)
        .where(Result.created_at < cutoff, *extra_where)
        .order_by(Result.created_at)
        .limit(chunk_size)
    )
    return (
        update(Result)
        .where(Result.id.in_(candidate_chunk), Result.created_at < cutoff, *extra_where)
        .values(**values)
        .execution_options(synchronize_session=False)
    )


# Each sweep's guard, written as its partial index's predicate is (the constants as literals), so
# the planner can prove it under any driver.
def sample_failures_guard() -> list[Any]:
    """``ix_results_unpurged_created``."""
    return [
        Result.sample_failures_purged_at.is_(None),
        Result.sample_failures.isnot(None),
        func.jsonb_typeof(Result.sample_failures) != sql_constant("null"),
    ]


def observed_list_guard() -> list[Any]:
    """``ix_results_unpurged_observed``. The ``->`` operator, not ``observed_value["…"]``: on
    PostgreSQL 14+ SQLAlchemy renders that as a JSONB subscript, which never matches the
    index's ``->`` (#2751)."""
    inner = Result.observed_value.op("->", return_type=JSONB)(sql_constant("observed_value"))
    return [func.jsonb_typeof(inner) == sql_constant("array")]


def observed_unparsed_guard() -> list[Any]:
    """``ix_results_unpurged_unparsed``."""
    return [Result.observed_value.has_key(sql_constant("unparsed_value"))]


def purge_expired_sample_failures(
    session: Session,
    *,
    retention_days: int,
    now: datetime | None = None,
    chunk_size: int = CHUNK_SIZE,
) -> int:
    """Scrub `sample_failures` and the two PII-bearing `observed_value` shapes
    (list-shaped set-oriented expectations, and a monitor's raw `unparsed_value`
    cell) from results older than ``retention_days``.
    """
    if retention_days <= 0:
        return 0
    moment = now or _now()
    cutoff = moment - timedelta(days=retention_days)

    sample_progress = 0
    observed_progress = 0
    unparsed_progress = 0

    def _on_sample_batch(n: int) -> None:
        nonlocal sample_progress
        sample_progress += n

    def _on_observed_batch(n: int) -> None:
        nonlocal observed_progress
        observed_progress += n

    def _on_unparsed_batch(n: int) -> None:
        nonlocal unparsed_progress
        unparsed_progress += n

    def _log_progress() -> None:
        log.info(
            "sample_failures_purged",
            purged=sample_progress,
            sample_failures_purged=sample_progress,
            observed_value_purged=observed_progress,
            unparsed_value_purged=unparsed_progress,
            total_purged=sample_progress + observed_progress + unparsed_progress,
            retention_days=retention_days,
            cutoff=cutoff.isoformat(),
        )

    try:
        _purge_column(
            session,
            cutoff=cutoff,
            extra_where=sample_failures_guard(),
            values={"sample_failures": null(), "sample_failures_purged_at": moment},
            chunk_size=chunk_size,
            on_batch=_on_sample_batch,
        )

        # #1253: observed_value's sibling half of the same PII-minimisation gap.
        _purge_column(
            session,
            cutoff=cutoff,
            extra_where=observed_list_guard(),
            values={"observed_value": null()},
            chunk_size=chunk_size,
            on_batch=_on_observed_batch,
        )

        # #1267: the third observed_value shape — a monitor's raw, potentially-PII
        # target cell (`{"unparsed_value": ..., "column": ...}`), a different
        # mechanism (#989) than the set-oriented-expectation list above.
        _purge_column(
            session,
            cutoff=cutoff,
            extra_where=observed_unparsed_guard(),
            values={"observed_value": null()},
            chunk_size=chunk_size,
            on_batch=_on_unparsed_batch,
        )
    finally:
        _log_progress()

    return sample_progress + observed_progress + unparsed_progress


def _never_picked_up(run: Run) -> bool:
    """A ``queued`` run no worker has touched: one being admitted or started has a reason."""
    return run.status == "queued" and run.queued_reason is None


def reap_stuck_runs(
    session: Session,
    *,
    threshold_minutes: int,
    now: datetime | None = None,
    queued_threshold_minutes: int = 0,
    broker_idle: Callable[[], bool] | None = None,
) -> list[Run]:
    """Drive runs stuck in a non-terminal state past ``threshold_minutes`` to ``failed``.

    A ``queued`` run no worker has picked up is failed sooner, past
    ``queued_threshold_minutes``, when ``broker_idle()`` says the broker holds no message at
    all: its task was lost (#2638). With messages waiting it may be in a backlog, so it keeps
    the long threshold.
    """
    moment = now or _now()
    reference = func.coalesce(Run.started_at, Run.created_at)
    candidates: dict[uuid.UUID, Run] = {}
    if threshold_minutes > 0:
        cutoff = moment - timedelta(minutes=threshold_minutes)
        for run in session.scalars(
            select(Run).where(Run.status.in_(_NON_TERMINAL_STATUSES), reference < cutoff)
        ):
            candidates[run.id] = run
    lost_ids: set[uuid.UUID] = set()
    if queued_threshold_minutes > 0 and broker_idle is not None:
        queued_cutoff = moment - timedelta(minutes=queued_threshold_minutes)
        unclaimed = list(
            session.scalars(
                select(Run).where(
                    Run.status == "queued",
                    Run.queued_reason.is_(None),
                    Run.created_at < queued_cutoff,
                )
            )
        )
        # Read after the runs: a message published since cannot belong to one of them.
        if unclaimed and broker_idle():
            for run in unclaimed:
                candidates[run.id] = run
                lost_ids.add(run.id)
    # Each one re-read under a lock: a run a worker finished since is not stuck, and one a
    # worker has picked up since is not lost.
    stuck = [
        run
        for run in candidates.values()
        if still_non_terminal(session, run) and (run.id not in lost_ids or _never_picked_up(run))
    ]
    if candidates and not stuck:
        session.commit()  # nothing pending; releases the row locks the re-reads took
    reaped_ids = [str(run.id) for run in stuck]  # capture before commit expires attrs
    # Hygiene (#318): aggregates already ignore these, but the run's own detail page
    # would otherwise show a half-populated set.
    discard_ids = [run.id for run in stuck if run.status == "running"]
    # Only `running` runs emitted an OpenLineage START; capture before the flip so
    # only those get the terminal close.
    started_ids = list(discard_ids)
    lost_run_ids = [str(run.id) for run in stuck if run.id in lost_ids]
    by_metric: Counter[platform_metrics.PlatformFailure] = Counter()
    for run in stuck:
        if run.id in lost_ids:
            reason = run_dispatch.LOST_QUEUED_REASON
            by_metric[platform_metrics.PlatformFailure.LOST_QUEUED] += 1
        elif _never_picked_up(run):
            reason = run_dispatch.NEVER_PICKED_UP_REASON
            by_metric[platform_metrics.PlatformFailure.NEVER_PICKED_UP] += 1
        else:
            reason = run_dispatch.REAPED_REASON
            by_metric[platform_metrics.PlatformFailure.STUCK] += 1
        run_dispatch.mark_dispatch_failed(run, at=moment, reason=reason)
    if stuck:
        session.commit()
        for failure, count in by_metric.items():
            platform_metrics.record_platform_failures(failure, count)
        for run_id in discard_ids:
            discard_run_results(session, run_id)
        log.warning(
            "stuck_runs_reaped",
            count=len(stuck),
            threshold_minutes=threshold_minutes,
            queued_threshold_minutes=queued_threshold_minutes,
            run_ids=reaped_ids,
            lost_queued_run_ids=lost_run_ids,
        )
        # Close each dangling START with a terminal FAIL (ADR 0034) after the flip
        # commits. Lazy import breaks the lineage↔run_service cycle; fail-open.
        from backend.app.lineage import dispatch as lineage_dispatch

        for run_id in started_ids:
            lineage_dispatch.emit_run_lineage_terminal(session, run_id=run_id)
    return stuck


def fail_run_worker_lost(
    session: Session, *, run_id: uuid.UUID, now: datetime | None = None
) -> bool:
    """Drive a single run to ``failed`` after its worker process died (#755)."""
    run = session.get(Run, run_id)
    if run is None or run.status not in _NON_TERMINAL_STATUSES:
        return False
    if not still_non_terminal(session, run):
        session.commit()  # nothing pending; releases the row lock the re-read took
        return False
    moment = now or _now()
    was_running = run.status == "running"
    run_dispatch.mark_dispatch_failed(run, at=moment, reason=run_dispatch.WORKER_LOST_REASON)
    session.commit()
    platform_metrics.record_platform_failures(platform_metrics.PlatformFailure.WORKER_LOST)
    if was_running:
        # SIGKILLed child cleared nothing (#318); same hygiene reasoning as the reaper.
        discard_run_results(session, run_id)
    log.warning("run_failed_worker_lost", run_id=str(run_id), was_running=was_running)
    # Same OpenLineage close-the-dangling-START contract as the reaper; fail-open.
    if was_running:
        from backend.app.lineage import dispatch as lineage_dispatch

        lineage_dispatch.emit_run_lineage_terminal(session, run_id=run_id)
    return True
