"""Admission control: what a run will materialise, and whether the worker has room (#1998).

`RUN_MAX_SCAN_BYTES` / `RUN_MAX_SCAN_ROWS` bound ONE run's read. Nothing bounded the SUM
across the prefork children of one worker container, which is the measured failure mode:
four overlapping 1M-row flat-file runs want ~3.1 GiB of child resident memory against a
2 GiB worker (docs/site/architecture/perf-baseline.md).

A run reserves its estimate before materialising anything, and the estimate comes from the
size probe the read path already has to do — so nothing is guessed from the data. Lanes that
push work down to the warehouse hold no dataset in the worker and bypass admission for the
suite's own batch — but not for a comparison check, whose two sides materialise here whatever
the datasource is.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, replace
from typing import Any

from sqlalchemy.orm import Session

from backend.app.core.config import get_settings
from backend.app.core.logging import get_logger
from backend.app.core.memory_budget import Admission, MemoryBudget, get_memory_budget
from backend.app.core.secrets import get_secret_store
from backend.app.datasources import flatfile
from backend.app.datasources.base import FLAT_FILE_TYPES, ResolvedTarget, SampleSpec
from backend.app.datasources.registry import missing_credential, resolve_flatfile_secret
from backend.app.datasources.sql_engines import GENERIC_SQL_TYPES
from backend.app.db.models import COMPARISON_KIND, Check, Connection, Run, Suite
from backend.app.services import run_service, run_target

log = get_logger(__name__)

#: `runs.queued_reason` while a run is waiting for worker memory. A queued run is otherwise
#: waiting on the broker, which is a different thing to tell a user (or an LLM).
AWAITING_MEMORY = "awaiting_worker_memory"
#: `runs.queued_reason` from the moment a worker picks a run up until it starts evaluating:
#: the worker is connecting and reading the data. The lost-run reaper never touches it.
STARTING = "starting"

#: Datasource types that push their work down and hold no dataset in the worker. A bypass
#: here is a claim about the runner, not a gap — see `_dataset_estimate` for the unmetered case.
PUSHDOWN_TYPES: frozenset[str] = frozenset({"snowflake", *GENERIC_SQL_TYPES})


@dataclass(frozen=True)
class MemoryEstimate:
    """How much resident memory a run is expected to want, and on what evidence.

    ``exclusive`` means the size is not knowable up front, so the run may only start when
    nothing else holds budget — never "admit and hope".
    """

    bytes: int
    basis: str
    exclusive: bool = False


def _settings_expansion(path: str, file_format: str | None = None) -> float:
    from backend.app.datasources.flatfile import resolve_format

    settings = get_settings()
    # The reader's own format decision, so a path the runner reads as Parquet (`.pq`) or
    # JSON (`.jsonl`) is priced as what it will actually become in memory.
    fmt = resolve_format(path, file_format)
    if fmt == "parquet":
        return settings.run_admission_expansion_parquet
    if fmt == "json":
        return settings.run_admission_expansion_json
    if fmt == "csv" or path.lower().endswith((".tsv", ".txt")):
        return settings.run_admission_expansion_csv
    return settings.run_admission_expansion_default


def _sample_bytes(target: ResolvedTarget) -> int | None:
    """What a sampled read materialises — far less than the object, so it must not be
    throttled as if it were a full one.
    """
    if target.sampling is None:
        return None
    return target.sampling.rows * get_settings().run_admission_row_bytes


def _flat_file_estimate(connection: Connection, target: ResolvedTarget) -> MemoryEstimate | None:

    if missing_credential(connection.type, dict(connection.config), connection.secret_ref):
        # Nothing to probe the store with. The run fails on the same missing credential
        # moments later, but say so rather than leaving a materialising runner unmetered
        # and silent.
        log.info("run_admission_no_credential", connection_id=str(connection.id))
        return None
    sampled = _sample_bytes(target)
    if sampled is not None:
        # A sample is bounded by the sample whatever the object is, so it needs no probe at all.
        return MemoryEstimate(bytes=sampled, basis="flat_file_sample")
    if target.batch is not None:
        # Resolving a batch target means LISTING the store, which the run path does again
        # moments later — paying for it twice, on every re-queue, is exactly the cost
        # admission exists to avoid. The scan cap is the bound that read is guaranteed to
        # respect, so bound the estimate by the cap rather than by a second listing.
        cap = get_settings().run_max_scan_bytes
        if cap <= 0:
            return MemoryEstimate(bytes=0, basis="flat_file_batch_uncapped", exclusive=True)
        return MemoryEstimate(
            bytes=int(cap * get_settings().run_admission_expansion_default),
            basis="flat_file_batch_cap",
        )
    # A non-batch flat-file target carries the concrete path already, so this is one metadata
    # call and no listing.
    path = target.table
    stat = flatfile.file_stat(
        conn_type=connection.type,
        config=dict(connection.config),
        path=path,
        secret=resolve_flatfile_secret(
            conn_type=connection.type,
            config=dict(connection.config),
            secret_ref=connection.secret_ref,
            secret_store=get_secret_store(),
        ),
    )
    if stat.size is None:
        # The store would not say. Treat it as unknown, not as zero.
        return MemoryEstimate(bytes=0, basis="flat_file_size_unknown", exclusive=True)
    # Clamped by the scan cap: an over-cap object is refused before it is downloaded, so
    # reserving for the whole 5 GiB would make a run that fails in a second queue behind
    # every other one first.
    cap = get_settings().run_max_scan_bytes
    size = min(stat.size, cap) if cap > 0 else stat.size
    return MemoryEstimate(
        bytes=int(size * _settings_expansion(path, target.file_format)), basis="flat_file_size"
    )


def _unity_catalog_estimate(
    connection: Connection, target: ResolvedTarget, checks: list[Check]
) -> MemoryEstimate | None:
    """Sized by the runner's own row and width probes, so a small frame reserves what it
    needs instead of the whole frame cap (#2145): a count, a 1,000-row head and one length
    aggregate over a sampled draw (#2221), never the frame itself.
    """
    from backend.app.datasources.unity_catalog import (
        build_unity_catalog_runner,
        frame_lane_required,
    )

    if target.sampling is None:
        types = [c.expectation_type for c in checks if c.kind == "expectation"]
        if not frame_lane_required(types):
            return None
    if not connection.secret_ref or not target.catalog:
        log.info("run_admission_no_credential", connection_id=str(connection.id))
        return None
    settings = get_settings()
    if target.sampling is not None and 0 < settings.run_max_scan_rows < target.sampling.rows:
        # Refused by the sample cap before any probe or read, so it holds nothing.
        return MemoryEstimate(bytes=0, basis="uc_over_cap")
    try:
        runner = build_unity_catalog_runner(
            config=dict(connection.config),
            secret_ref=connection.secret_ref,
            secret_store=get_secret_store(),
            catalog=target.catalog,
            sampling=target.sampling,
        )
        try:
            rows, row_bytes = runner.probe_frame(table=target.table, schema=target.schema)
        finally:
            runner.close()
    except Exception:
        # A transient failure (a waking warehouse) can clear before the runner's own probes,
        # so reserve the most the runner would load rather than leave it unmetered.
        log.warning(
            "run_admission_uc_probe_failed", connection_id=str(connection.id), exc_info=True
        )
        if settings.run_max_frame_bytes > 0:
            return MemoryEstimate(bytes=settings.run_max_frame_bytes, basis="uc_probe_failed")
        return MemoryEstimate(bytes=0, basis="uc_probe_failed", exclusive=True)
    need = rows * row_bytes
    over_rows = target.sampling is None and 0 < settings.run_max_scan_rows < rows
    if over_rows or 0 < settings.run_max_frame_bytes < need:
        # Refused by the runner's row or frame cap before anything is read.
        return MemoryEstimate(bytes=0, basis="uc_over_cap")
    return MemoryEstimate(
        bytes=need, basis="uc_sample_width" if target.sampling else "uc_frame_width"
    )


def _iceberg_estimate(
    connection: Connection, target: ResolvedTarget, checks: list[Check]
) -> MemoryEstimate | None:
    """The native read materialises the whole current snapshot, so it is sized from the same
    manifest plan the row-cap probe uses, priced per row by Arrow type (#2146).

    Fixed-width columns cost nothing to price. Variable-width ones are sampled from the first
    rows of a few data files (#2221, #2820), because rows alone are width-blind and file bytes
    are blind to dictionary-encoded strings, which are small on disk and full-width in memory.
    """
    from backend.app.datasources.iceberg import (
        IcebergConfig,
        iceberg_credentials,
        load_iceberg_table,
        planned_row_count,
        snapshot_frame_bytes,
        summary_scan_fallback_reason,
    )
    from backend.app.datasources.monitors import (
        AGGREGATE,
        FRESHNESS,
        VOLUME,
    )

    kinds = {c.kind for c in checks}
    monitors = kinds & {FRESHNESS, VOLUME}
    # An aggregate monitor always scans its column, so it is priced like a read.
    scans = bool(kinds & {"expectation", AGGREGATE})
    if not scans and not monitors:
        return None
    config = IcebergConfig.model_validate(connection.config)
    secret, catalog_secret = iceberg_credentials(config, connection.secret_ref, get_secret_store())
    table = load_iceberg_table(config, secret, target.table, catalog_secret)
    if target.sampling is not None and "expectation" in kinds:
        monitors_scan = AGGREGATE in kinds or bool(
            monitors and summary_scan_fallback_reason(table) is not None
        )
        return _iceberg_sample_estimate(table, target.sampling, monitors_scan=monitors_scan)
    if scans:
        basis_prefix = "iceberg"
    else:
        # Monitors answer from snapshot metadata unless it cannot prove the answer; then the
        # volume/freshness fallback scans (a merge-on-read count materialises the tasks).
        reason = summary_scan_fallback_reason(table)
        if reason is None:
            log.info("run_admission_iceberg_metadata_only", connection_id=str(connection.id))
            return None
        log.info(
            "run_admission_iceberg_monitor_fallback",
            connection_id=str(connection.id),
            reason=reason,
        )
        basis_prefix = "iceberg_monitor_fallback"
    rows = planned_row_count(table)
    cap = get_settings().iceberg_scan_row_cap
    if cap > 0 and rows > cap:
        # Refused by the row-cap probe before anything is read, so it holds nothing.
        return MemoryEstimate(bytes=0, basis="iceberg_over_cap")
    if rows == 0:
        # A snapshot-less table reads nothing, so it is not charged the read's overhead.
        return MemoryEstimate(bytes=0, basis=f"{basis_prefix}_empty")
    need = snapshot_frame_bytes(table, rows)
    frame_cap = get_settings().run_max_frame_bytes
    if 0 < frame_cap < need and "expectation" in kinds:
        # The frame cap refuses the expectations' read before it starts (#2949). Expectations run
        # first and their refusal fails the run, so its monitors never scan either.
        return MemoryEstimate(bytes=0, basis="iceberg_over_cap")
    return MemoryEstimate(bytes=need, basis=f"{basis_prefix}_schema_width")


def _iceberg_sample_estimate(
    table: Any, sample: SampleSpec, *, monitors_scan: bool
) -> MemoryEstimate:
    """A sampled read holds the sample plus the largest data file it streams through (#2817),
    priced per row like a full read. Monitors still read the whole snapshot after it, so a suite
    whose monitors may scan reserves the larger of the two.
    """
    from backend.app.datasources.iceberg import (
        planned_row_count,
        sampled_frame_bytes,
        snapshot_frame_bytes,
    )

    settings = get_settings()
    if 0 < settings.run_max_scan_rows < sample.rows:
        # Refused by the sample cap before any read.
        return MemoryEstimate(bytes=0, basis="iceberg_over_cap")
    need = sampled_frame_bytes(table, sample)
    if 0 < settings.run_max_frame_bytes < need:
        # Refused by the frame cap before any read, which fails the run before its monitors.
        return MemoryEstimate(bytes=0, basis="iceberg_over_cap")
    if monitors_scan:
        rows = planned_row_count(table)
        cap = settings.iceberg_scan_row_cap
        if rows and not 0 < cap < rows:
            need = max(need, snapshot_frame_bytes(table, rows))
    if need == 0:
        return MemoryEstimate(bytes=0, basis="iceberg_sample_empty")
    return MemoryEstimate(bytes=need, basis="iceberg_sample_width")


def _comparison_bytes(checks: list[Check]) -> int:
    """Both sides of a comparison materialise in the worker whatever the datasource is
    (ADR 0015) — including on a pushdown connection, which otherwise holds nothing.
    """
    settings = get_settings()
    # Checks run one at a time and drop their sides, so the largest comparison is the peak.
    rows = max((_comparison_rows(c) for c in checks if c.kind == COMPARISON_KIND), default=0)
    return 2 * rows * settings.run_admission_comparison_row_bytes


def _comparison_rows(check: Check) -> int:
    """What each side is read up to: the check's own ``max_rows``, else the settings cap."""
    rows = (check.config or {}).get("max_rows")
    if isinstance(rows, int) and not isinstance(rows, bool) and rows > 0:
        return rows
    return get_settings().comparison_max_rows


def estimate_run_memory(session: Session, run: Run) -> MemoryEstimate | None:
    """What this run will hold in the worker, or ``None`` when admission does not apply.

    ``None`` covers three cases, all deliberate: a lane that holds no dataset in the worker
    and has no comparison checks (pushdown, an Iceberg suite of monitors only), a run whose
    graph will not execute anyway (``_run_suite`` produces the real error), and a datasource
    type with no estimator. The last is logged, so an unmetered materialising runner is
    visible rather than silent.
    """
    suite = session.get(Suite, run.suite_id)
    connection = session.get(Connection, suite.connection_id) if suite is not None else None
    if suite is None or connection is None:
        return None
    try:
        target = run_target.resolve_target(connection.type, suite.target)
    except Exception:
        return None
    checks = run_service.runnable_checks(session, suite.id)
    comparison = _comparison_bytes(checks)
    try:
        estimate = _dataset_estimate(run, connection, target, checks)
    except Exception:
        # A probe failure must not fail the run — the read path raises its own classified
        # error moments later, with a better message than anything available here.
        log.warning("run_admission_estimate_failed", run_id=str(run.id), exc_info=True)
        return None
    if not comparison:
        return estimate
    if estimate is None:
        return MemoryEstimate(bytes=comparison, basis="comparison_sides")
    return replace(estimate, bytes=estimate.bytes + comparison)


def _dataset_estimate(
    run: Run, connection: Connection, target: ResolvedTarget, checks: list[Check]
) -> MemoryEstimate | None:
    """The estimate for the suite's own batch, before comparison sides are added."""
    if connection.type in PUSHDOWN_TYPES:
        return None
    if connection.type in FLAT_FILE_TYPES:
        return _flat_file_estimate(connection, target)
    if connection.type == "unity_catalog":
        return _unity_catalog_estimate(connection, target, checks)
    if connection.type == "iceberg":
        return _iceberg_estimate(connection, target, checks)
    log.info(
        "run_admission_no_estimator",
        run_id=str(run.id),
        connection_type=connection.type,
    )
    return None


@dataclass(frozen=True)
class AdmissionDecision:
    """What the caller should do next with a run."""

    #: Re-queue and try again — the worker has no room right now.
    defer: bool
    #: Admitted only because the wait budget ran out, not because room appeared.
    timed_out: bool = False


def _reserve(budget: MemoryBudget, run_id: uuid.UUID, estimate: MemoryEstimate) -> Admission:
    amount = budget.budget_bytes if estimate.exclusive else estimate.bytes
    return budget.reserve(str(run_id), amount)


def admit(
    session: Session, *, run: Run, estimate: MemoryEstimate | None, waited_out: bool
) -> AdmissionDecision:
    """Try to claim room for ``run``. Never fails the run: it defers, or it admits."""
    if estimate is None:
        return AdmissionDecision(defer=False)
    budget = get_memory_budget()
    if budget is None:
        return AdmissionDecision(defer=False)
    outcome = _reserve(budget, run.id, estimate)
    if outcome.admitted:
        log.info(
            "run_admission_granted",
            run_id=str(run.id),
            estimate_bytes=estimate.bytes,
            basis=estimate.basis,
            exclusive=estimate.exclusive,
            used_bytes=outcome.used_bytes,
            degraded=outcome.degraded,
        )
        return AdmissionDecision(defer=False)
    if waited_out:
        log.warning(
            "run_admission_timeout",
            run_id=str(run.id),
            estimate_bytes=estimate.bytes,
            basis=estimate.basis,
            used_bytes=outcome.used_bytes,
        )
        return AdmissionDecision(defer=False, timed_out=True)
    log.info(
        "run_admission_deferred",
        run_id=str(run.id),
        estimate_bytes=estimate.bytes,
        basis=estimate.basis,
        used_bytes=outcome.used_bytes,
    )
    return AdmissionDecision(defer=True)


def release(run_id: uuid.UUID) -> None:
    """Hand a run's reservation back. Safe to call when nothing was reserved."""
    budget = get_memory_budget()
    if budget is not None:
        budget.release(str(run_id))


def claim_queued(session: Session, *, run: Run) -> bool:
    """Mark a still-``queued`` run as picked up by a worker; ``False``, changing nothing, when
    it is not queued any more (failed by the reaper, or finished), so the delivery must do
    nothing. Re-read under a row lock: a reaper failing the run at the same moment either sees
    the mark or has already won the row.
    """
    session.refresh(run, with_for_update=True)
    if run.status != "queued":
        session.commit()  # releases the row lock
        return False
    run.queued_reason = STARTING
    session.commit()
    return True


def set_queued_reason(session: Session, *, run: Run, reason: str | None) -> None:
    """Record WHY a run is sitting in ``queued`` — or clear it once it is not."""
    if run.queued_reason == reason:
        return
    run.queued_reason = reason
    session.commit()


def carry(estimate: MemoryEstimate | None) -> dict[str, Any] | None:
    """The estimate as retry kwargs, so a deferred run does not re-probe the store."""
    if estimate is None:
        return None
    return {"bytes": estimate.bytes, "basis": estimate.basis, "exclusive": estimate.exclusive}


def from_carry(carried: dict[str, Any] | None) -> MemoryEstimate | None:
    if not carried:
        return None
    return MemoryEstimate(
        bytes=int(carried["bytes"]),
        basis=str(carried["basis"]),
        exclusive=bool(carried["exclusive"]),
    )
