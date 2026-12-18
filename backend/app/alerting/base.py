"""The ``ResultPublisher`` seam + the boundary-crossing report DTOs (ADR 0011)."""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final, Literal, Protocol, runtime_checkable

from backend.app.alerting.delivery import DeliveryOutcome, Destination

# Failing severity tiers (worst last) — a run is alert-worthy when any check lands in one of these
# (or the run failed to execute).
from backend.app.db.models import FAILING_TIERS

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

__all__ = [
    "FAILING_TIERS",
    "HEALTH_FAILING",
    "HEALTH_RECOVERED",
    "AlertPublisher",
    "AlertUndeliverableError",
    "CheckReport",
    "ConnectionHealthReport",
    "HealthPublisher",
    "IncidentCard",
    "PollStalenessReport",
    "ResultPublisher",
    "RunReport",
    "mark_already_logged",
    "was_already_logged",
]

# The two connection-health transitions worth telling someone about (#837).
HealthState = Literal["failing", "recovered"]


class AlertUndeliverableError(RuntimeError):
    """Raised by the composite when a workspace-level edge reached NO channel —
    every channel either failed or quietly skipped as unconfigured. Callers doing
    #843 delivered-first bookkeeping catch this to leave the flag unset (retry next
    tick) instead of recording a delivery that never happened.
    """


# #1226: when EVERY channel fails, the composite's fan-out logs each failing channel with a full
# traceback (`log.exception`) before re-raising the LAST one so the caller can tell "genuinely
# undelivered" from "delivered".
_ALREADY_LOGGED_ATTR = "_dataq_alerting_already_logged"


def mark_already_logged(exc: BaseException) -> None:
    """Tag ``exc`` as already logged with a full traceback by the composite
    fan-out, so the logging processor chain can downgrade a later
    ``log.exception(...)`` on it to a ``warning`` instead of re-logging the same
    traceback (#1226, centralized in the chain by #1261).
    """
    setattr(exc, _ALREADY_LOGGED_ATTR, True)


def was_already_logged(exc: BaseException) -> bool:
    """Whether ``exc`` was already logged with a full traceback by the composite fan-out (see
    :func:`mark_already_logged`). Read by the structlog processor chain
    (`core.logging._downgrade_already_logged_exceptions`, #1261), not by callers directly —
    nothing in ``backend/app`` should need to import this beyond the composite (which sets it).
    """
    return bool(getattr(exc, _ALREADY_LOGGED_ATTR, False))


HEALTH_FAILING: Final[HealthState] = "failing"
HEALTH_RECOVERED: Final[HealthState] = "recovered"


@dataclass(frozen=True)
class IncidentCard:
    """The stateful-incident reference a publisher carries alongside the per-result
    report (ADR 0034 #761). The alert stays per-result (its own dedup/snooze); this
    is the durable object it *references* so a ticket/webhook links to the open
    incident and arrives with the deterministic evidence card attached.
    """

    incident_id: uuid.UUID
    check_id: uuid.UUID
    check_name: str
    status: str
    occurrence_count: int
    is_new: bool
    evidence: dict[str, Any] | None
    #: The most recent SUCCEEDED `rca_narrative` response for this incident (#1633),
    #: or `None` when nobody has ever generated one — RCA is on-demand, never
    #: automatic, so this is the common case, not a degraded one (#1647).
    narrative: dict[str, Any] | None = None


@dataclass(frozen=True)
class CheckReport:
    """One check's outcome, shaped for an outbound notification."""

    check_name: str
    expectation_type: str
    status: str
    metric_value: float | None
    observed_value: dict[str, Any] | None
    expected_value: dict[str, Any] | None
    sample_summary: dict[str, Any] | None
    # Whether a null `sample_summary` is this deployment's zero-sample privacy mode
    # (#1676) rather than genuinely having had nothing to redact — the same
    # third-reading-of-a-null-sample distinction #1873 added to REST/MCP, extended
    # here so an alert doesn't silently look identical to "nothing was found"
    # (#1880 review).
    sample_suppressed: bool = False
    # The check this result belongs to, so an alert can pair it with its incident
    # by identity — check names are not unique (#2108 review).
    check_id: uuid.UUID | None = None
    # Which columns of `sample_summary` were masked and why (#2255) — the same pair the REST
    # and MCP read paths return, so an alert reader can tell an inherited mask from an own
    # tag. `redaction_reasons` has exactly the keys of `redacted_columns`; its values are
    # `run_service.RedactionReason`.
    redacted_columns: tuple[str, ...] = ()
    redaction_reasons: Mapping[str, str] = field(default_factory=dict)
    # Why `metric_value` was withheld (None = as recorded): an aggregate min/max cell of a
    # sensitive column (#2240), the `run_service.RedactionReason` vocabulary.
    metric_value_redaction: str | None = None
    # Why values in `expected_value` read `<redacted>` (None = as recorded): they are values
    # of a sensitive column (#2691), the same vocabulary.
    expected_value_redaction: str | None = None


@dataclass(frozen=True)
class RunReport:
    """A completed run's redacted outcome — the unit a ``ResultPublisher`` sends."""

    run_id: uuid.UUID
    suite_id: uuid.UUID
    suite_name: str
    run_status: str
    datasource_type: str
    target_label: str
    worst_severity: str | None
    counts: dict[str, int]
    checks: list[CheckReport]
    finished_at: datetime | None
    # Run metadata for actionable alerts (#416) — env, when it ran, what triggered it, and a deep
    # link to the run-detail page.
    env: str | None = None
    started_at: datetime | None = None
    triggered_by: str | None = None
    run_url: str | None = None
    owner: str | None = None
    # The stateful incidents this run's failing checks reference (ADR 0034 #761) — one per breaching
    # check that has an active incident, each carrying its deterministic evidence card.
    incidents: list[IncidentCard] = field(default_factory=list)
    #: ``None`` for a new alert: every destination. For a repeat of the previous run's alert,
    #: only the destinations whose last delivery for this suite failed (#2639); a publisher
    #: sends nowhere else, and the in-app feed, which already holds the alert, writes nothing.
    redeliver_only: frozenset[Destination] | None = None

    @property
    def duration_seconds(self) -> float | None:
        """Wall-clock run duration in seconds, or ``None`` if either endpoint is
        missing (e.g. a run that failed before it started).
        """
        if self.started_at is None or self.finished_at is None:
            return None
        return (self.finished_at - self.started_at).total_seconds()

    @property
    def success(self) -> bool:
        """Data-quality verdict: the run executed cleanly *and* nothing breached.
        Derived (not stored) so it can never drift from ``worst_severity`` — the
        same drift-free pattern as the count properties below.
        """
        return self.run_status == "succeeded" and self.worst_severity is None

    @property
    def total_checks(self) -> int:
        return sum(self.counts.values())

    @property
    def failed_checks(self) -> int:
        """Checks that genuinely breached (``fail`` + ``critical``) — ``warn`` is
        surfaced via ``worst_severity``, not counted as a failure here.
        """
        return self.counts.get("fail", 0) + self.counts.get("critical", 0)

    @property
    def has_failures(self) -> bool:
        """Alert-worthy: the run couldn't execute, or any check breached a tier
        (incl. ``warn``). Publishers/routing refine *whether* to send on top of
        this (severity-aware routing + the per-suite on-fail/warn/always policy).
        """
        return self.run_status == "failed" or any(
            self.counts.get(tier, 0) for tier in FAILING_TIERS
        )


#: Statuses that produced no verdict: the check ran into an error, or was skipped.
UNVERIFIED_STATUSES = frozenset({"error", "skip"})


def unverified_checks(report: RunReport) -> list[CheckReport]:
    """Checks that neither passed nor breached — ``report.success`` is True over them, so a
    renderer saying "all N checks passed" must consult this first.
    """
    return [c for c in report.checks if c.status in UNVERIFIED_STATUSES]


@dataclass(frozen=True)
class ConnectionHealthReport:
    """A connection's poll-health transition — the unit a ``HealthPublisher`` sends."""

    connection_id: uuid.UUID
    connection_name: str
    connection_type: str
    state: HealthState
    consecutive_failures: int
    reason: str | None
    last_polled_at: datetime | None
    connection_url: str | None = None

    @property
    def is_failing(self) -> bool:
        """Whether this is the failure edge (vs the recovery edge)."""
        return self.state == HEALTH_FAILING


@dataclass(frozen=True)
class PollStalenessReport:
    """Workspace-wide orchestration-poll staleness (#1052) — the signal that cannot lie."""

    state: HealthState
    connection_count: int
    most_recent_polled_at: datetime | None
    threshold_seconds: int

    @property
    def is_failing(self) -> bool:
        """Whether this is the failure edge (vs the recovery edge)."""
        return self.state == HEALTH_FAILING


@runtime_checkable
class ResultPublisher(Protocol):
    """Sends a completed run's redacted ``RunReport`` to an external channel."""

    def publish(self, session: Session, report: RunReport) -> Sequence[DeliveryOutcome] | None:
        """Deliver ``report``; return one outcome per destination it was due to send to
        (#2639). ``None`` reports nothing: a channel with no tracked destination (in-app).
        """
        ...


@dataclass(frozen=True)
class PipelineBaselineReport:
    """A bound pipeline whose latest run failed, that ran unusually long or short, or that is
    overdue (#1653) — before any DQ check has had a chance to fail.
    """

    state: HealthState
    provider: str
    pipeline_or_dag_id: str
    env: str
    #: The latest succeeded run's duration, and how it compares to the prior ones (None when the
    #: duration is not the reason, or on recovery).
    duration_seconds: float | None = None
    mean_duration_seconds: float | None = None
    z_score: float | None = None
    #: Hours since the last succeeded run, and the cadence threshold it exceeded.
    hours_since_last_success: float | None = None
    overdue_threshold_hours: float | None = None
    #: The provider's id for the latest run when that run failed, and when it was recorded.
    #: Never its error text: that is the provider's free text and stays inside DataQ.
    failed_run_id: str | None = None
    failed_at: datetime | None = None

    @property
    def is_failing(self) -> bool:
        """Whether this is the failure edge (vs the recovery edge)."""
        return self.state == HEALTH_FAILING

    @property
    def is_overdue(self) -> bool:
        return self.overdue_threshold_hours is not None

    @property
    def is_slow_or_fast(self) -> bool:
        return self.z_score is not None

    @property
    def is_failed_run(self) -> bool:
        return self.failed_run_id is not None


#: The workspace-level signals a `HealthPublisher` delivers outside any single connection.
WorkspaceSignalReport = PollStalenessReport | PipelineBaselineReport


@runtime_checkable
class HealthPublisher(Protocol):
    """Sends a connection's poll-health transition to an external channel."""

    def publish_health(self, session: Session, report: ConnectionHealthReport) -> bool:
        """Deliver a connection's poll-health edge (#837); return whether a message
        actually left this process (``False`` = quietly skipped, e.g. the channel is
        unconfigured — a skip must never read as delivered, #1101).
        """
        ...

    def publish_workspace_signal(self, session: Session, report: WorkspaceSignalReport) -> bool:
        """Deliver a workspace-level signal edge — poll staleness (#1052) or a pipeline baseline
        (#1653); return whether a message actually left this process (``False`` = quietly
        skipped, e.g. the channel is unconfigured — a skip must never read as delivered).
        """
        ...


@runtime_checkable
class AlertPublisher(ResultPublisher, HealthPublisher, Protocol):
    """A channel that can deliver **both** a run outcome and a connection-health edge."""
