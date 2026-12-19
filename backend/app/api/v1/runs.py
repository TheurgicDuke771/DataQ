"""Run / result / pipeline-run read API — the results surface (PR-C0b)."""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.app.api.v1._base import (
    PIPELINE_RUNS_LIST,
    RUNS_LIST,
    TOTAL_COUNT_HEADER,
    ApiModel,
    ApiRequestModel,
    cursor_page_responses,
    finish_page,
    read_cursor,
)
from backend.app.core.auth import get_current_user
from backend.app.core.roles import is_workspace_admin
from backend.app.db.models import (
    COMPARISON_KIND,
    PIPELINE_RUN_STATUSES,
    RUN_STATUSES,
    Check,
    PipelineRun,
    Run,
    User,
)
from backend.app.db.session import get_db
from backend.app.orchestration import markers
from backend.app.services import (
    audit_service,
    gate_service,
    orchestration_service,
    privacy_settings_service,
    run_comparison,
    run_dispatch,
    suite_service,
    test_results_import,
    trigger_labels,
)
from backend.app.services import run_service as svc
from backend.app.services.comparison_report import (
    REPORT_MEDIA_TYPES,
    ComparisonReportInvalidError,
    build_report,
)
from backend.app.services.suite_authz import require_permission
from backend.app.services.value_set_redaction import redact_expected_value_with_state

router = APIRouter(tags=["runs"])

_CURSOR_DESCRIPTION = (
    "Start the page after the row this cursor names (the `X-Next-Cursor` header of the previous "
    "page of the same list). Costs the same at any depth, where a large `offset` costs in "
    "proportion to it. Opaque; send it instead of `offset`, never with it (422). Take "
    "`X-Total-Count` from the first page: a cursor page does not carry it. A row that commits "
    "after the cursor has passed its timestamp can be missed."
)
_LIST_LIMIT_DEFAULT = 50
_LIST_LIMIT_MAX = 200


class RunRead(ApiModel):
    """A DQ suite run (execution lifecycle; `status` is execution, not pass/fail)."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    suite_id: uuid.UUID
    # The asset resolved from the suite's target, stamped at dispatch (ADR 0034, #760) — run history
    # records the asset it actually ran against.
    asset_id: uuid.UUID | None = None
    status: str  # queued | running | succeeded | failed | cancelled
    triggered_by: str | None
    # `triggered_by` for display (#1735): the triggering user's name or email, the schedule, or
    # the orchestration provider. NULL when the marker has no known shape — show it as stored.
    triggered_by_label: str | None = None
    started_at: datetime | None
    finished_at: datetime | None
    created_at: datetime
    # Data-quality outcome — distinct from `status` (execution lifecycle): a run is `succeeded` even
    # when checks fail.
    checks_total: int = 0
    checks_passed: int = 0
    worst_severity: str | None = None  # warn | fail | critical | None (all passed)
    # Result rows deleted with their checks since the run finished (#2348). The outcome above is
    # the one recorded at completion, so it still counts them; the run's result list does not.
    results_removed: int = 0
    # A redaction-safe reason for a `failed` run (#605) — a fixed classified
    # message (never raw adapter text). NULL for non-failed runs and older rows.
    failure_reason: str | None = None
    # Why a `queued` run is still queued (#1998): `awaiting_worker_memory` when worker memory
    # admission control is holding it back, `starting` once a worker has picked it up and is
    # connecting and reading its data (#2638). NULL = waiting on the broker for a worker.
    queued_reason: str | None = None


class CheckAsOfRead(ApiModel):
    """A check's identity as it WAS when a result was written — `engine` (ADR 0036),
    `dimension` (ADR 0038), `expectation_type`, `kind`, name and tested column resolved
    from `check_versions` at the result's own `created_at`, never the check's current
    row — so a check re-pointed or re-classified after a run never relabels that run's
    results (#1489/#1613). The two sides of a comparison row may therefore differ.

    `resolved_from` says how trustworthy that is: `version` = a snapshot in effect at the
    result; `later_version` = every snapshot postdates the result (clock skew), so the
    earliest stands in; `live` = the check has no version history, so its CURRENT row
    stands in and may postdate the result. Only `version` is genuinely as-of.
    """

    name: str | None
    kind: str | None
    engine: str
    expectation_type: str | None
    dimension: str | None
    column: str | None
    resolved_from: svc.CheckAsOfSource | None = None


class ResultRead(ApiModel):
    """One check's result within a run. `metric_value` is the SQL-aggregatable
    badness scalar (ADR 0012); `observed_value`/`expected_value` are GX summary values.
    `check` is the check's identity AS OF this result (#1613), never its current state.

    `redaction` (#424, `zero_sample` added #1873): `full`/`partial`/`none` describe
    column-policy-based redaction of a REAL persisted sample; `zero_sample` means this
    deployment's zero-sample privacy mode (`GET /admin/deployment.zero_sample_mode`)
    never persisted a sample for this result at all. Only a `null` sample that genuinely
    never had one — a passing check, or a check kind/type with no row-level data — omits
    the field.
    A "sampled" caveat must key on `sampling.sampled`, NOT rows < total_rows
    (`total_rows` is legitimately null for head samples).
    """

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    check_id: uuid.UUID
    status: str  # pass | warn | fail | critical | skip | error
    metric_value: float | None
    metric_value_redaction: svc.RedactionReason | None = Field(
        default=None,
        description=(
            "Non-null when `metric_value` was withheld (sent as null): the metric is one literal "
            "cell of the tested column (an `aggregate` min/max) and that column is sensitive. "
            "The value names the rung that masked it, in the `redaction_reasons` vocabulary. "
            "Null means `metric_value` is as recorded."
        ),
    )
    duration_ms: int | None = Field(
        description=(
            "The check's share of the wall time of the step that evaluated it, in milliseconds. "
            "Checks evaluated together (a suite's expectations in one batch, its freshness, "
            "volume and aggregate monitors, its DQX checks in one job) split that step's time "
            "evenly, so the shares of a run add up to its evaluation time; a check evaluated "
            "alone (a comparison, an anomaly, schema-drift or PII-drift monitor, a Snowflake DMF "
            "check) gets its own. Null when nothing was evaluated (a skipped check, or one whose "
            "engine was unavailable), and on results recorded before runtimes were kept."
        ),
    )
    observed_value: dict[str, Any] | None
    expected_value: dict[str, Any] | None
    expected_value_redaction: svc.RedactionReason | None = Field(
        default=None,
        description=(
            "Non-null when values in `expected_value` were withheld (each reads `<redacted>`): "
            "they are values of the tested column, which is sensitive. Every key that does not "
            "describe the check (a value set, a pattern, a bound, a DQX limit) is withheld. The "
            "value names the rung that masked them, in the `redaction_reasons` vocabulary. Null "
            "means `expected_value` is as recorded."
        ),
    )
    sample_failures: dict[str, Any] | None  # column-aware redaction (#415); see `redaction` below
    redaction: Literal["full", "partial", "none", "zero_sample"] | None = None
    redacted_columns: list[str] = Field(default_factory=list)
    redaction_reasons: dict[str, svc.RedactionReason] = Field(
        default_factory=dict,
        description=(
            "Why each entry of `redacted_columns` was masked, keyed by column — the same key set. "
            "`own_tag`: the column's own warehouse classification; `inherited_tag`: `sensitive` "
            "inherited through recorded column lineage; `policy`: the suite's `pii_columns`; "
            "`unclassified`: fail-closed mode and nothing cleared the column; `detected`: the "
            "profiler found PII-shaped values; `classifier`: the read-time name/value heuristic; "
            "`default_mask`: nobody classified the column, so masking is precautionary."
        ),
    )
    sampling: dict[str, Any] | None = None
    check: CheckAsOfRead | None = None


class RunDetailRead(RunRead):
    results: list[ResultRead]


class CheckProgressRead(ApiModel):
    """One check's progress; `status` is null while the check is still pending."""

    check_id: uuid.UUID
    name: str
    status: str | None  # null = pending | pass | warn | fail | critical | skip | error


class RunProgressRead(ApiModel):
    """Compact live-progress view for polling: run lifecycle + per-check
    resolution + a status histogram + elapsed time. Lighter than the full
    run+results detail. `completed_checks == 0` on a running run is NORMAL
    (checks resolve in batches, #318 — see `batched_pending`), not stuck.
    """

    run_id: uuid.UUID
    suite_id: uuid.UUID
    status: str  # queued | running | succeeded | failed | cancelled
    total_checks: int
    completed_checks: int
    counts: dict[str, int]  # histogram over result statuses (all keys present)
    checks: list[CheckProgressRead]
    started_at: datetime | None
    finished_at: datetime | None
    elapsed_ms: int | None = None
    #: Why a `queued` run is still queued (#1998) — `awaiting_worker_memory` while admission
    #: control holds it back, `starting` once a worker has it and is connecting and reading its
    #: data; NULL means it is waiting on the broker for a worker.
    queued_reason: str | None = None
    #: True when at least one unresolved check belongs to a kind that resolves as a GROUP rather
    #: than one at a time (everything but `comparison`).
    batched_pending: bool = False


class TestResultsImportRead(ApiModel):
    """What importing the run's own test results did (ADR 0057).

    ``status`` is ``queued``, ``pending`` (retried for up to 24 hours after the first attempt),
    or a final ``imported``, ``partial``, ``unavailable`` or ``failed``. ``reason`` says why it is
    pending or gave up: ``missing``, ``stale``, ``malformed``, ``config_invalid``,
    ``import_error``, ``partial``, ``superseded``, ``timed_out``, ``turned_off`` or
    ``retry_error``.
    ``last_reason`` is the reason a run that gave up was last pending, and ``detail`` says more
    (``read_failed`` when the artefacts could not be read). The counts are the last attempt's;
    ``unmapped`` counts, by reason, the tests that could not be placed on an asset."""

    model_config = ConfigDict(extra="ignore")
    __test__ = False  # not a pytest class, despite its name

    status: str
    reason: str | None = None
    last_reason: str | None = None
    detail: str | None = None
    at: datetime | None = None
    imported: int | None = None
    already_imported: int | None = None
    not_recorded_disabled: int | None = None
    failed: int | None = None
    duplicates: int | None = None
    over_cap: int | None = None
    unmapped: dict[str, int] = Field(default_factory=dict)


class PipelineRunRead(ApiModel):
    """A monitored orchestrator pipeline/DAG run (`pipeline_runs` ≠ `runs`)."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    provider: str  # one of ORCHESTRATION_PROVIDERS (db/models.py — adf | airflow | dbt)
    connection_id: uuid.UUID
    provider_run_id: str
    pipeline_or_dag_id: str
    env: str
    status: str
    started_at: datetime | None
    finished_at: datetime | None
    failure_reason: str | None
    created_at: datetime
    #: DQ runs this pipeline run triggered (newest first), correlated server-side so a
    #: colliding `triggered_by` marker fails closed to `[]` instead of claiming another
    #: row's run (#1728). Visibility-scoped like `/runs`.
    triggered_run_ids: list[uuid.UUID] = Field(default_factory=list)
    #: Set when the connection imports the run's own test results (ADR 0057); null otherwise.
    test_results_import: TestResultsImportRead | None = None
    #: The runs that import wrote, one per asset suite, newest first, visibility-scoped like
    #: `triggered_run_ids`. Kept apart from it: an import run records results the orchestrator
    #: already evaluated, it is not a suite the pipeline run triggered.
    imported_run_ids: list[uuid.UUID] = Field(default_factory=list)


class ComparisonSideRead(ApiModel):
    """One run's result for a check. `observed_value` is redacted exactly as on
    `GET /runs/{id}`; failing-row samples are never carried here.
    """

    result_id: uuid.UUID
    status: str  # pass | warn | fail | critical | skip | error
    metric_value: float | None
    #: As on `ResultRead`: non-null when `metric_value` was withheld (sent as null).
    metric_value_redaction: svc.RedactionReason | None = None
    observed_value: dict[str, Any] | None
    check: CheckAsOfRead


class ComparisonDeltaRead(ApiModel):
    """`status_change`: `improved`/`regressed` rank pass < warn < fail < critical;
    `changed` is a transition through `skip`/`error`, which carry no rank;
    `added`/`removed` mean the check has a result on only one side. `metric_delta`
    is target minus base, `metric_delta_pct` relative to a non-zero base; both null
    when either side has no metric or withholds it (`metric_value_redaction`).
    `metric_changed` is true whenever the two recorded metrics differ — including when
    only ONE side has one, or a side's metric is withheld, in which case the deltas are
    null because no difference can be stated.
    """

    status_change: run_comparison.StatusChange
    metric_delta: float | None
    metric_delta_pct: float | None
    metric_changed: bool


class ComparisonRowRead(ApiModel):
    check_id: uuid.UUID
    #: The target side's check name, else the base side's (a removed check).
    label: str
    base: ComparisonSideRead | None
    target: ComparisonSideRead | None
    delta: ComparisonDeltaRead


class ComparisonRunRead(RunRead):
    #: False while the run is queued or running — its side of the diff is partial.
    results_final: bool


class ComparisonSummaryRead(ApiModel):
    changed: int
    unchanged: int
    improved: int
    regressed: int
    added: int
    removed: int
    metric_changed: int


class RunComparisonRead(ApiModel):
    """Two runs of one suite diffed check by check: `base` is the run in the path,
    `target` the other. Rows are ordered by label.
    """

    base: ComparisonRunRead
    target: ComparisonRunRead
    summary: ComparisonSummaryRead
    rows: list[ComparisonRowRead]


_OUTCOME_FIELDS = ("checks_total", "checks_passed", "worst_severity")


def _outcome_update(outcome: tuple[int, int, str | None] | None) -> dict[str, object]:
    """Map a `check_outcome_counts` tuple (or None for a run with no results) onto
    the RunRead outcome fields — shared by the list and detail endpoints so both
    read models graft identically (#571).
    """
    return dict(zip(_OUTCOME_FIELDS, outcome or (0, 0, None), strict=True))


def run_reads(
    db: Session,
    runs: Sequence[Run],
    outcomes: Mapping[uuid.UUID, tuple[int, int, str | None]] | None = None,
    *,
    viewer: User | None = None,
) -> list[RunRead]:
    """`RunRead`s with the trigger label grafted, plus the data-quality outcome when
    ``outcomes`` is given (a just-queued or just-cancelled run reports none). ``viewer``
    scopes which upstream-suite names a suite-trigger label may show (ADR 0051).
    """
    labels = trigger_labels.trigger_labels(
        db,
        [r.triggered_by for r in runs],
        viewer_id=viewer.id if viewer else None,
        include_all=is_workspace_admin(viewer) if viewer else False,
    )
    removed = svc.removed_result_counts(db, [r.id for r in runs]) if outcomes is not None else {}
    reads = []
    for run in runs:
        update: dict[str, object] = {"triggered_by_label": labels.get(run.triggered_by or "")}
        if outcomes is not None:
            update |= _outcome_update(outcomes.get(run.id))
            update["results_removed"] = removed.get(run.id, 0)
        reads.append(RunRead.model_validate(run).model_copy(update=update))
    return reads


@router.get(
    "/runs",
    response_model=list[RunRead],
    summary="List runs",
    responses=cursor_page_responses(
        "Total runs visible to the caller (#1108) — the same accessible-suite-scoped "
        "population this page's limit/offset slice into (workspace-admins see every "
        "suite). Before this, `/runs` had `limit` only and could not be paged at all; "
        "a page shorter than `limit` doesn't by itself prove there's no more — "
        "compare against this header."
    ),
)
def list_runs(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
    response: Response,
    suite_id: uuid.UUID | None = None,
    run_status: Annotated[
        str | None,
        Query(
            alias="status",
            description=(
                "Filter by run execution status. Closed vocabulary — a value outside "
                f"{list(RUN_STATUSES)} is a 422, never a silent empty page."
            ),
        ),
    ] = None,
    trigger: Annotated[
        str | None,
        Query(
            pattern=r"^[a-z][a-z0-9_]*$",
            description=(
                "Filter by what started the run: the kind prefix of `triggered_by` "
                "(`manual`, `schedule`, `mcp`, `probe`, `suite`, or a provider such as `adf`)."
            ),
        ),
    ] = None,
    created_from: Annotated[
        datetime | None,
        Query(description="Runs created at or after this instant (inclusive)."),
    ] = None,
    created_until: Annotated[
        datetime | None,
        Query(description="Runs created before this instant (exclusive)."),
    ] = None,
    exclude_run_id: Annotated[
        uuid.UUID | None,
        Query(description="Leave this run out of the page and of the total."),
    ] = None,
    limit: int = Query(default=_LIST_LIMIT_DEFAULT, ge=1, le=_LIST_LIMIT_MAX),
    offset: int = Query(default=0, ge=0),
    cursor: str | None = Query(default=None, description=_CURSOR_DESCRIPTION),
) -> list[RunRead]:
    # When a suite is named, gate on it up front so an inaccessible/unknown suite 404s (existence
    # hidden) rather than silently returning [].
    if suite_id is not None:
        require_permission(db, suite_id, current_user.id, minimum="view")
    # A `status` outside the closed vocabulary is a 422, not a confident `200 []` + `X-Total-Count:
    # 0` that reads as "no runs in that status" (#828; the same gate `/pipeline_runs` and
    # `/incidents` apply).
    svc.validate_read_filters(status=run_status)
    include_all = is_workspace_admin(current_user)
    after = read_cursor(RUNS_LIST, cursor, offset)
    # The header carries the total (#1108, matching #925's /assets shape) — the response BODY stays
    # a bare list so an existing caller keeps parsing it unchanged. A page asked for by cursor
    # leaves it out: the total is the first page's to report, and counting it again on every
    # page is what would make deep paging cost what the cursor saves.
    if cursor is None:
        response.headers[TOTAL_COUNT_HEADER] = str(
            svc.count_runs(
                db,
                user_id=current_user.id,
                suite_id=suite_id,
                status=run_status,
                include_all=include_all,
                trigger=trigger,
                created_from=created_from,
                created_until=created_until,
                exclude_run_id=exclude_run_id,
            )
        )
    # One row over the page: if it exists there is a next page, and its cursor is set.
    runs = finish_page(
        response,
        svc.list_runs(
            db,
            user_id=current_user.id,
            suite_id=suite_id,
            status=run_status,
            limit=limit + 1,
            offset=offset,
            include_all=include_all,
            trigger=trigger,
            created_from=created_from,
            created_until=created_until,
            exclude_run_id=exclude_run_id,
            after=after,
        ),
        limit=limit,
        page_list=RUNS_LIST,
    )
    # Graft each run's data-quality outcome (total/passed/worst-severity) in one
    # grouped query, so the list can flag failing checks behind a `succeeded` run.
    outcomes = svc.check_outcome_counts(db, [r.id for r in runs])
    return run_reads(db, runs, outcomes, viewer=current_user)


def _asset_column_tags(db: Session, suite: Any, run: Any = None) -> dict[str, str] | None:
    """Thin alias for `run_service.asset_column_tags` — see its docstring."""
    return svc.asset_column_tags(db, suite, run)


def _result_read(
    result: Any,
    *,
    as_of: svc.CheckAsOf,
    policy: dict[str, Any] | None = None,
    tags: dict[str, str] | None = None,
    zero_sample_mode: bool,
) -> ResultRead:
    """Map a `Result` ORM row to `ResultRead`, redacting `sample_failures`. `as_of` is the
    check's identity when THIS result was written (#1489/#1613) — it drives the redactors
    (column, type), `zero_sample_suppressed` (kind, engine) and the `check` block alike.
    """
    tested_column, expectation_type = as_of.context
    metric = svc.redact_metric_value(
        result.metric_value,
        as_of=as_of,
        policy=policy,
        tags=tags,
        observed=result.observed_value,
        expected=result.expected_value,
    )
    zero_sample = svc.zero_sample_suppressed(
        status=result.status,
        check_kind=as_of.kind,
        engine=as_of.engine,
        zero_sample_mode=zero_sample_mode,
    )
    expected = redact_expected_value_with_state(
        result.expected_value, tested_column=tested_column, policy=policy, tags=tags
    )
    expected_redaction = expected.redaction if expected is not None else None
    sample, redaction, redacted_columns, redaction_reasons = svc.redact_sample_failures_with_state(
        result.sample_failures,
        tested_column=tested_column,
        policy=policy,
        tags=tags,
        zero_sample=zero_sample,
    )
    return ResultRead(
        id=result.id,
        check_id=result.check_id,
        status=result.status,
        metric_value=metric.value,
        metric_value_redaction=metric.redaction,
        duration_ms=result.duration_ms,
        observed_value=svc.redact_observed_value(
            result.observed_value,
            tested_column=tested_column,
            expectation_type=expectation_type,
            policy=policy,
            tags=tags,
        ),
        # A GX result echoes the check's kwargs here (#2686); what was withheld, and why, is
        # named beside it (#2691).
        expected_value=expected.config if expected is not None else result.expected_value,
        expected_value_redaction=expected_redaction,
        sample_failures=sample,
        redaction=redaction,
        redacted_columns=redacted_columns,
        redaction_reasons=redaction_reasons,
        # Passed through verbatim (#595): the record holds a strategy name, three counts and an
        # optional seed — DataQ-authored metadata about the READ, not target data.
        sampling=result.sampling,
        check=(
            CheckAsOfRead.model_validate(as_of, from_attributes=True)
            if as_of.resolved_from is not None
            else None
        ),
    )


def _exposed_result_ids(
    results: Sequence[ResultRead], *, expectation_types: Mapping[uuid.UUID, str | None]
) -> list[str]:
    """Which of these results actually surfaced regulated data to the caller."""
    return [
        str(r.id)
        for r in results
        if r.redaction in {"none", "partial"}
        or svc.observed_value_exposes_cells(
            r.observed_value, expectation_type=expectation_types.get(r.id)
        )
    ]


def _audit_result_read(
    db: Session,
    user: User,
    *,
    run: Any,
    results: Sequence[ResultRead],
    expectation_types: Mapping[uuid.UUID, str | None],
) -> None:
    """Record a read of a run's results (G1 / #431, `action_class='access'`)."""
    exposed = _exposed_result_ids(results, expectation_types=expectation_types)
    audit_service.record_access(
        db,
        action="run_results.read",
        entity_type="run",
        entity_id=run.id,
        actor=user,
        exposed=bool(exposed),
        detail={
            "suite_id": str(run.suite_id),
            "result_count": len(results),
            "exposed_result_ids": exposed,
        },
    )


@router.get("/runs/{run_id}", response_model=RunDetailRead, summary="Get a run with its results")
def get_run(
    run_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> RunDetailRead:
    run = svc.get_run(db, run_id)
    if run is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="run not found")
    # Gate on the run's suite: a caller who can't see the suite can't see its
    # runs (404 hides the run id too, matching the suite existence-hiding rule).
    suite = require_permission(db, run.suite_id, current_user.id, minimum="view")
    results = svc.list_results(db, run_id)
    checks = {c.id: c for c in db.scalars(select(Check).where(Check.suite_id == run.suite_id))}
    policy = suite.column_policy
    tags = _asset_column_tags(db, suite, run)
    # Per-RESULT check identity as of when each result was written (#1489) — not the check's
    # current state. `kind`/`engine` follow the same rule (#1880 review): `CheckVersion`
    # snapshots both so a stale result is never re-labeled by a later edit, and
    # `zero_sample_suppressed` needs the engine as of THIS result — a `dmf`-engine check never
    # had a row-level sample regardless of the privacy setting. The same snapshot is what the
    # payload's `check` block shows (#1613). One `check_versions` read.
    as_of = svc.historical_check_snapshots(db, results, checks)
    # Resolved once per request (#1887), not per result.
    zero_sample_mode = privacy_settings_service.zero_sample_mode(db)
    # `Run` has no `results` relationship to validate a RunDetailRead from directly, so validate
    # the run fields (as RunRead), graft the data-quality outcome (#571 — else checks_total/passed
    # stay at the 0/0 default here), and attach the separately-fetched, redaction-gated results.
    outcomes = svc.check_outcome_counts(db, [run.id])
    expectation_types = {r.id: as_of[r.id].expectation_type for r in results}
    reads = [
        _result_read(
            r,
            as_of=as_of[r.id],
            policy=policy,
            tags=tags,
            zero_sample_mode=zero_sample_mode,
        )
        for r in results
    ]
    _audit_result_read(
        db, current_user, run=run, results=reads, expectation_types=expectation_types
    )
    return RunDetailRead(
        **run_reads(db, [run], outcomes, viewer=current_user)[0].model_dump(),
        results=reads,
    )


def _visible_run(db: Session, run_id: uuid.UUID, user: User) -> tuple[Any, Any]:
    """The run and its suite, or 404 — the same existence-hiding gate as `GET /runs/{id}`."""
    run = svc.get_run(db, run_id)
    if run is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="run not found")
    return run, require_permission(db, run.suite_id, user.id, minimum="view")


@router.get(
    "/runs/{run_id}/compare/{other_run_id}",
    response_model=RunComparisonRead,
    summary="Compare two runs of a suite check by check",
    responses={
        422: {
            "description": "`runs_not_comparable` — the runs belong to different suites, "
            "or the same run was given twice."
        }
    },
)
def compare_runs(
    run_id: uuid.UUID,
    other_run_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> RunComparisonRead:
    base, suite = _visible_run(db, run_id, current_user)
    target, _ = _visible_run(db, other_run_id, current_user)
    diff = run_comparison.compare_runs(
        db, base=base, target=target, suite=suite, actor=current_user
    )
    outcomes = svc.check_outcome_counts(db, [base.id, target.id])
    base_read, target_read = run_reads(db, [base, target], outcomes, viewer=current_user)
    return RunComparisonRead(
        base=ComparisonRunRead(**base_read.model_dump(), results_final=diff.base_results_final),
        target=ComparisonRunRead(
            **target_read.model_dump(), results_final=diff.target_results_final
        ),
        summary=ComparisonSummaryRead(**diff.summary),
        rows=[ComparisonRowRead.model_validate(row, from_attributes=True) for row in diff.rows],
    )


@router.get(
    "/runs/{run_id}/progress",
    response_model=RunProgressRead,
    summary="Poll a run's live progress (lifecycle + per-check status)",
)
def get_run_progress(
    run_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> RunProgressRead:
    run = svc.get_run(db, run_id)
    if run is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="run not found")
    # Same suite-scoped gate as the run detail: can't see the suite → 404 the run.
    require_permission(db, run.suite_id, current_user.id, minimum="view")
    progress = svc.get_run_progress(db, run)
    return RunProgressRead(
        run_id=run.id,
        suite_id=run.suite_id,
        status=run.status,
        total_checks=progress.total_checks,
        completed_checks=progress.completed_checks,
        counts=progress.counts,
        checks=[
            CheckProgressRead(check_id=c.check_id, name=c.name, status=c.status)
            for c in progress.checks
        ],
        queued_reason=run.queued_reason,
        started_at=run.started_at,
        finished_at=run.finished_at,
        elapsed_ms=progress.elapsed_ms,
        batched_pending=progress.batched_pending,
    )


@router.post(
    "/runs/{run_id}/cancel",
    response_model=RunRead,
    summary="Cancel a queued or running run",
)
def cancel_run(
    run_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> RunRead:
    """Cancel a non-terminal run. `edit`-gated (same capability as triggering).

    Marks the run `cancelled` at once and revokes its Celery task, which stops a queued run.
    A run already executing is told to stop within about two seconds (the worker polls its
    status). The datasource statement in flight is then cancelled through its driver on
    PostgreSQL, Redshift, MySQL/MariaDB, Trino, Athena and Databricks; on SQL Server the
    driver sends the cancel signal (an engine that ignores it, such as Babelfish, runs the
    statement on). No later statement starts. On Snowflake and BigQuery the statement in
    flight runs to its end or the query limit. A Databricks DQX job is cancelled at its next
    status check (about ten seconds). A file or Iceberg run finishes its batch of expectation
    checks, which are validated together, before it stops. The database may still be working
    for a few seconds after the run reads `cancelled`. An already-finished
    run (succeeded/failed/cancelled) -> 409. Cancel may race a fast run to completion: a 200
    does not mean the run stopped before it finished.
    """
    run = svc.get_run(db, run_id)
    if run is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="run not found")
    # Cancel is a control action on the suite's runs → edit (404 hides the run
    # for a caller who can't see the suite, matching the read endpoints).
    require_permission(db, run.suite_id, current_user.id, minimum="edit")
    if not svc.cancel_run(db, run):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="run is already finished")
    run_dispatch.revoke_run(run.celery_task_id)
    return run_reads(db, [run], viewer=current_user)[0]


@router.get(
    "/pipeline_runs",
    response_model=list[PipelineRunRead],
    summary="List monitored orchestrator pipeline/DAG runs",
    responses=cursor_page_responses(
        "Total pipeline runs matching the `provider`/`status` filters (#1108) — the "
        "same unfiltered-by-paging population this page's limit/offset slice into. "
        "#928 added `offset` but shipped only that half of the /assets paging "
        "shape; a page shorter than `limit` doesn't by itself prove there's no "
        "more — compare against this header."
    ),
)
def list_pipeline_runs(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
    response: Response,
    provider: str | None = None,
    run_status: Annotated[
        str | None,
        Query(
            alias="status",
            description=(
                "Filter by pipeline-run status. Closed vocabulary — a value outside "
                f"{list(PIPELINE_RUN_STATUSES)} is a 422, never a silent empty page."
            ),
        ),
    ] = None,
    limit: int = Query(default=_LIST_LIMIT_DEFAULT, ge=1, le=_LIST_LIMIT_MAX),
    offset: int = Query(default=0, ge=0),
    cursor: str | None = Query(default=None, description=_CURSOR_DESCRIPTION),
) -> list[PipelineRunRead]:
    """Paged (#928): before this, `limit` capped at 200 with no `offset`, so the 200 most recent
    runs were the only ones any client could ever see — and a caller passing `?offset=` got it
    silently discarded by FastAPI and re-read page 1 forever. A paging loop therefore "counted"
    20,200 rows against a 211-row table.
    """
    orchestration_service.validate_read_filters(provider=provider, status=run_status)
    after = read_cursor(PIPELINE_RUNS_LIST, cursor, offset)
    if cursor is None:  # a cursor page leaves the total to the first page (see `/runs`)
        response.headers[TOTAL_COUNT_HEADER] = str(
            orchestration_service.count_pipeline_runs(db, provider=provider, status=run_status)
        )
    pipeline_runs = finish_page(
        response,
        orchestration_service.list_pipeline_runs(
            db,
            provider=provider,
            status=run_status,
            limit=limit + 1,
            offset=offset,
            after=after,
        ),
        limit=limit,
        page_list=PIPELINE_RUNS_LIST,
    )
    return _pipeline_run_reads(db, current_user, pipeline_runs)


def _pipeline_run_reads(
    db: Session, current_user: User, pipeline_runs: Sequence[PipelineRun]
) -> list[PipelineRunRead]:
    """Pipeline runs with the DQ runs they triggered and the runs their test-results import
    wrote, both scoped to the suites the caller can see. One builder for every route that
    returns `PipelineRunRead`, so no route ships the fields empty."""
    triggered = markers.triggered_runs(db, pipeline_runs).by_pipeline_run
    accessible = suite_service.accessible_suite_ids(
        current_user.id, include_all=is_workspace_admin(current_user)
    )
    visible = set(
        db.scalars(
            select(Run.id).where(
                Run.id.in_({rid for ids in triggered.values() for rid in ids}),
                Run.suite_id.in_(accessible),
            )
        )
    )
    imported = test_results_import.imported_runs(db, pipeline_runs, visible_suite_ids=accessible)
    return [
        PipelineRunRead.model_validate(p).model_copy(
            update={
                "triggered_run_ids": [r for r in triggered.get(p.id, []) if r in visible],
                "imported_run_ids": [r.id for r in imported[p.id][0]],
            }
        )
        for p in pipeline_runs
    ]


@router.get(
    "/orchestration/pipelines",
    response_model=list[PipelineRunRead],
    summary="List monitored pipelines with their latest run status",
)
def list_pipelines(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
    provider: str | None = None,
    env: str | None = None,
    limit: int = Query(default=_LIST_LIMIT_DEFAULT, ge=1, le=_LIST_LIMIT_MAX),
) -> list[PipelineRunRead]:
    """The pipeline status view: one row per monitored pipeline (provider /
    pipeline-or-dag / env), carrying its most-recent run, most-recently-active
    first. Auth-only gated (orchestration monitoring, not suite-scoped); the
    per-run feed is `/pipeline_runs`.
    """
    orchestration_service.validate_read_filters(provider=provider, env=env)
    pipelines = orchestration_service.list_pipelines(db, provider=provider, env=env, limit=limit)
    return _pipeline_run_reads(db, current_user, pipelines)


class GateRequest(ApiRequestModel):
    """A pipeline stage asking whether it may continue (ADR 0046)."""

    provider: Literal["adf", "airflow", "dbt"]
    pipeline_or_dag_id: str = Field(min_length=1, max_length=256)
    env: Literal["dev", "qa", "uat", "prod"]
    provider_run_id: str = Field(min_length=1, max_length=256)
    fail_on: Literal["warn", "fail", "critical"] = Field(
        default="fail", description="The lowest check severity that fails the gate."
    )
    trigger: bool = Field(
        default=True,
        description=(
            "Start the bound suites' runs for this pipeline run (needs `edit`), or only report on "
            "runs that already exist for it (`view`)."
        ),
    )


class GateSuiteRead(ApiModel):
    suite_id: uuid.UUID
    run_id: uuid.UUID | None
    run_status: str | None
    state: Literal["awaiting_trigger", "running", "passed", "failed", "error"]
    checks_total: int
    checks_passed: int
    worst_severity: str | None
    has_error: bool


class GateRead(ApiModel):
    state: Literal["awaiting_trigger", "running", "passed", "failed", "error"]
    fail_on: str
    triggered_by: str
    created_runs: int
    retry_after_seconds: int | None
    suites: list[GateSuiteRead]


@router.post(
    "/orchestration/gate",
    response_model=GateRead,
    summary="Ask whether a pipeline may continue: start and report its bound suites' runs",
)
def pipeline_gate(
    payload: GateRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
) -> GateRead:
    """Idempotent per `provider_run_id`: poll the same request until `state` is terminal
    (`passed`, `failed` or `error`). DataQ never pauses or fails the pipeline itself.
    """
    outcome = gate_service.evaluate_gate(
        db,
        user_id=current_user.id,
        provider=payload.provider,
        pipeline_or_dag_id=payload.pipeline_or_dag_id,
        env=payload.env,
        provider_run_id=payload.provider_run_id,
        fail_on=payload.fail_on,
        trigger=payload.trigger,
    )
    return GateRead.model_validate(outcome, from_attributes=True)


class NearMissRead(ApiModel):
    """A currently-active #1186 trigger-binding env mismatch (#1199)."""

    provider: str
    pipeline_or_dag_id: str
    run_env: str
    binding_env: str
    updated_at: datetime


@router.get(
    "/orchestration/near-misses",
    response_model=list[NearMissRead],
    summary="List current trigger-binding env-mismatch near-misses (#1186/#1199)",
)
def list_near_misses(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
    suite_id: Annotated[
        uuid.UUID | None,
        Query(description="Narrow to near-misses on one suite's trigger bindings."),
    ] = None,
) -> list[NearMissRead]:
    """Surfaces the `workspace_health` `trigger_env_near_miss:*` rows #1194 already
    writes on every ingest-time env mismatch, decoded back to their
    `(provider, pipeline_or_dag_id, run_env, binding_env)` tuple. Before this route
    the only way to see one was `psql` (#1199).
    """
    return [
        NearMissRead(
            provider=r.provider,
            pipeline_or_dag_id=r.pipeline_or_dag_id,
            run_env=r.run_env,
            binding_env=r.binding_env,
            updated_at=r.updated_at,
        )
        for r in orchestration_service.list_env_near_misses(
            db,
            user_id=current_user.id,
            include_all=is_workspace_admin(current_user),
            suite_id=suite_id,
        )
    ]


# ───────────────────────── comparison report download (ADR 0015 §4) ──


@router.get(
    "/runs/{run_id}/results/{result_id}/comparison_report",
    summary="Download a comparison result's report (derived, never stored)",
    response_class=Response,
    responses={
        200: {
            "description": "The report file, CSV or XLSX as `fmt` asks.",
            "content": {
                media: {"schema": {"type": "string", "format": "binary"}}
                for media in REPORT_MEDIA_TYPES.values()
            },
        }
    },
)
def download_comparison_report(
    run_id: uuid.UUID,
    result_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[Session, Depends(get_db)],
    fmt: Annotated[str, Query(pattern="^(csv|xlsx)$")] = "csv",
) -> Response:
    """CSV/XLSX derived at request time from the persisted **redacted** buckets
    (ADR 0015 §4 — a stored file would bypass redaction and the retention
    sweep). Same authz + redaction as the run-detail read; format is chosen at
    download time, nothing persists server-side.
    """
    run = svc.get_run(db, run_id)
    if run is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="run not found")
    suite = require_permission(db, run.suite_id, current_user.id, minimum="view")
    result = next((r for r in svc.list_results(db, run_id) if r.id == result_id), None)
    if result is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="result not found")
    check = db.get(Check, result.check_id)
    if check is None or check.kind != COMPARISON_KIND:
        raise ComparisonReportInvalidError(
            "this result is not a comparison check result",
            detail={"result_id": str(result_id)},
        )
    redacted = svc.redact_sample_failures(
        result.sample_failures,
        policy=suite.column_policy,
        tags=_asset_column_tags(db, suite, run),
    )
    payload, media_type = build_report(fmt, sample=redacted, observed=result.observed_value)
    # AFTER the render, not before: `build_report` can raise, and an event recording a download that
    # never happened is worse than a missing one — a reader cannot tell it from a real access.
    audit_service.record_access(
        db,
        action="comparison_report.download",
        entity_type="result",
        entity_id=result.id,
        actor=current_user,
        exposed=True,
        detail={"run_id": str(run_id), "suite_id": str(run.suite_id), "format": fmt},
    )
    filename = f"comparison-{result_id}.{fmt}"
    return Response(
        content=payload,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
