"""OrchestrationProvider seam (ADF now; Airflow next) — ADR 0004."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal, Protocol, runtime_checkable

from backend.app.core.errors import DataQError
from backend.app.core.jsonsafe import storable_text, text_problem
from backend.app.db.models import PIPELINE_FAILURE_REASON_MAX_LENGTH, PIPELINE_RUN_ID_MAX_LENGTH
from backend.app.lineage.identity import NodeIdentity

if TYPE_CHECKING:
    from backend.app.core.config import Settings


class MalformedEventError(DataQError):
    """A well-authenticated event whose body is missing required fields → 422."""

    status_code = 422
    code = "orchestration_event_malformed"


@dataclass(frozen=True)
class RunUpdate:
    """One pipeline/DAG run observation, normalised across providers."""

    provider_run_id: str
    pipeline_or_dag_id: str
    resource_name: str
    status: str
    started_at: datetime | None = None
    finished_at: datetime | None = None
    failure_reason: str | None = None

    def __post_init__(self) -> None:
        # Whatever the orchestrator wrote as the reason, it never decides whether the failure
        # is recorded: one over-long message would otherwise fail its whole poll, every poll.
        if self.failure_reason is not None:
            reason = storable_text(str(self.failure_reason))
            if len(reason) > PIPELINE_FAILURE_REASON_MAX_LENGTH:
                reason = reason[: PIPELINE_FAILURE_REASON_MAX_LENGTH - 1] + "…"
            object.__setattr__(self, "failure_reason", reason)


#: A test outcome, normalised: the provider's own word for each maps onto one of these.
EXTERNAL_TEST_STATUSES = ("pass", "warn", "fail", "error", "skipped")


@dataclass(frozen=True)
class ExternalTestResult:
    """One externally evaluated test and its outcome in one provider run (ADR 0057 §1)."""

    unique_id: str
    name: str
    #: The provider's name for the kind of test (for dbt, ``not_null``, a package's
    #: ``pkg.test``, or ``singular``).
    test_type: str
    column: str | None
    #: The provider node the test checks, a key of `ExternalTestBatch.datasets` when that node
    #: is physical; None when the provider names no single node.
    attached_to: str | None
    #: The provider's declared severity, lower case (dbt's are ``warn`` and ``error``), or None.
    severity: str | None
    status: str
    failures: int | None
    execution_time_s: float | None
    #: The data-quality dimension the provider's test type measures (ADR 0057 §8), or None
    #: when it has no mapping: an unclassified test, never a default.
    dimension: str | None = None
    #: When the test's query ran; None when it never did (a skipped test).
    started_at: datetime | None = None
    completed_at: datetime | None = None


@dataclass(frozen=True)
class ExternalTestBatch:
    """The test outcomes of one provider run, with what is needed to place each on an asset:
    the physical nodes' warehouse identities and the platform they are named on."""

    provider_run_id: str
    pipeline_or_dag_id: str
    generated_at: datetime | None
    #: The warehouse platform naming the datasets (``snowflake``, ``databricks``,
    #: ``postgres`` ...), which decides how a name is canonicalised for lineage.
    adapter_type: str
    datasets: Mapping[str, NodeIdentity]
    #: Nodes with no physical table (a model never materialised): a test on one maps to no
    #: asset.
    virtual_nodes: frozenset[str]
    results: tuple[ExternalTestResult, ...]
    #: Every test the project defines at this run, ran or not: a test that was imported before
    #: and is missing here has been removed, while one merely not selected is still in it.
    known_tests: frozenset[str] = frozenset()


class PipelineRunRef(Protocol):
    """The two fields of a recorded pipeline run that name it to its provider."""

    @property
    def provider_run_id(self) -> str: ...

    @property
    def pipeline_or_dag_id(self) -> str: ...


@dataclass(frozen=True)
class ExternalTestsUnavailable:
    """Why a run's test results could not be read: ``missing`` (no artifacts yet),
    ``stale`` (the artifacts belong to another run) or ``malformed`` (unreadable or over
    the size limit). The first two can change on a later read; ``malformed`` will not.
    ``generated_at`` is when the ``stale`` artefacts were written, where the provider knows it:
    written after the run finished, they come from a newer build, which has replaced the run's
    own unless an overlapping run's upload is still to land."""

    reason: Literal["missing", "stale", "malformed"]
    detail: str = ""
    generated_at: datetime | None = None


@dataclass(frozen=True)
class AlertPing:
    """A webhook event that signals *something happened* without a run identity."""

    monitor_condition: str  # "fired" | "resolved" (lower-cased)
    resource_name: str | None = None  # e.g. the ADF factory name, when derivable
    pipeline_or_dag_id: str | None = None  # alert dimension, when present
    fired_at: datetime | None = None


def identifier_problem(update: RunUpdate | AlertPing) -> str | None:
    """Why an observation's identifiers cannot be stored or matched, naming the one at fault.

    Unlike the failure reason they are not repaired: a cleaned or cut id names another run."""
    named: list[tuple[str, str | None, int | None]] = [
        ("resource name", update.resource_name, None)
    ]
    if isinstance(update, RunUpdate):  # an alert's pipeline is only logged
        named += [
            ("pipeline or DAG id", update.pipeline_or_dag_id, PIPELINE_RUN_ID_MAX_LENGTH),
            ("run id", update.provider_run_id, PIPELINE_RUN_ID_MAX_LENGTH),
        ]
    for name, value, limit in named:
        if value is None:
            continue
        if problem := text_problem(value):
            return f"{name}: {problem}"
        if limit is not None and len(value) > limit:
            return f"{name}: longer than {limit} characters"
    return None


@dataclass(frozen=True)
class WebhookAuthDescriptor:
    """A provider's inbound-webhook auth scheme.

    ``secret_setting`` names the `Settings` attribute holding the KV secret NAME
    (never the secret value itself) for this provider's webhook.
    """

    mode: Literal["url_token", "hmac"]
    secret_setting: str

    def secret_name(self, settings: Settings) -> str:
        return getattr(settings, self.secret_setting)  # type: ignore[no-any-return]

    @property
    def description(self) -> str:
        if self.mode == "url_token":
            return "Shared secret in the URL (?token=…), constant-time checked"
        return "HMAC-SHA256 signature header (X-DataQ-Signature)"


@runtime_checkable
class OrchestrationProvider(Protocol):
    """Provider-agnostic monitoring interface — ADF reference impl, Airflow next."""

    provider: str
    # What a person reads wherever the provider is named — run labels, alerts (#2354). The
    # `provider` value above stays the identifier in markers, bindings and API payloads.
    display_name: str
    # The `connections.config` JSONB key whose value a `RunUpdate.resource_name` is matched against
    # to attribute a run to an orchestrator connection (`factory_name` for ADF, `base_url` for
    # Airflow).
    resource_config_key: str

    # The `connections.config` key listing the pipelines a connection owns (`jobs` for dbt), or
    # None when the provider's runs are not declared up front. Read-only, so an implementation
    # may narrow it (a class attribute `None` or `"jobs"`).
    @property
    def pipelines_config_key(self) -> str | None: ...

    # True when one env may hold several connections of this provider, told apart by
    # `resource_config_key` (dbt projects). The schema's unique indexes on `connections` must
    # agree, and such a provider must set `pipelines_config_key`: a binding names a pipeline,
    # not a connection, so the pipelines of one env's connections may not overlap.
    @property
    def multiple_per_env(self) -> bool: ...

    webhook_auth: WebhookAuthDescriptor

    def parse_event(self, payload: bytes, headers: Mapping[str, str]) -> RunUpdate | AlertPing:
        """Authenticated webhook body → normalised `RunUpdate`, or an
        `AlertPing` when the event has no run identity (alert-schema channel).
        """
        ...

    def fetch_run_detail(
        self, config: Mapping[str, Any], secret: str, provider_run_id: str
    ) -> RunUpdate:
        """Authoritative REST lookup of a single run, used to enrich a webhook event before
        persistence. ``config`` is the orchestrator connection's config (factory / subscription
        / SP identity); ``secret`` is its credential. Raises on transport / auth failure — the
        caller decides whether to fail soft.
        """
        ...

    def list_recent_runs(
        self, config: Mapping[str, Any], secret: str, since: datetime
    ) -> list[RunUpdate]:
        """REST poll for the 10-min fallback path: the provider's recent
        **succeeded** runs updated at/after ``since``, normalised to `RunUpdate`.
        """
        ...
