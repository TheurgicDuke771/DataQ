"""OrchestrationProvider seam (ADF now; Airflow next) — ADR 0004."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal, Protocol, runtime_checkable

from backend.app.core.errors import DataQError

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


@dataclass(frozen=True)
class AlertPing:
    """A webhook event that signals *something happened* without a run identity."""

    monitor_condition: str  # "fired" | "resolved" (lower-cased)
    resource_name: str | None = None  # e.g. the ADF factory name, when derivable
    pipeline_or_dag_id: str | None = None  # alert dimension, when present
    fired_at: datetime | None = None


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
