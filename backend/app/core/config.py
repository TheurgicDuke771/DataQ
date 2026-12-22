import ssl
from functools import lru_cache
from pathlib import Path
from typing import Final, Literal

from pydantic import Field, ValidationInfo, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from backend.app.core.s3_endpoint import S3AddressingStyle, normalize_endpoint_url

# Lives here (not in `secrets.py`, which imports this module) so the startup validator and the
# `_build_store` fallback cannot drift apart.
_REDIS_STORE_REMOVED: Final = (
    "SECRET_STORE='redis' was removed in ADR 0039 — the store kept credentials in "
    "plaintext. Use SECRET_STORE=openbao (set OPENBAO_ADDR + OPENBAO_TOKEN; "
    "`docker compose up` starts the vault) and re-enter connection credentials. "
    "Then PURGE the old plaintext values, which outlive the switch: "
    "redis-cli --scan --pattern 'dataq:secret:*' | xargs -r redis-cli del. See "
    "docs/site/adr/0039-openbao-self-hosted-secret-backend.md"
)

# Named constants because `_blank_email_transport_means_default` must hand back the same values a
# blank env var falls through to.
AuthEmailTlsMode = Literal["starttls", "implicit", "none"]
_DEFAULT_AUTH_EMAIL_SMTP_PORT: Final = 587
_DEFAULT_AUTH_EMAIL_TLS_MODE: Final[AuthEmailTlsMode] = "starttls"
_AUTH_EMAIL_TRANSPORT_DEFAULTS: Final[dict[str, object]] = {
    "auth_email_smtp_port": _DEFAULT_AUTH_EMAIL_SMTP_PORT,
    "auth_email_tls_mode": _DEFAULT_AUTH_EMAIL_TLS_MODE,
}

# Default MCP transport Host allowlist (ACA internal-ingress shape + compose service name +
# loopback); override via MCP_ALLOWED_HOSTS (#728).
_MCP_DEFAULT_ALLOWED_HOSTS = ("*.azurecontainerapps.io", "api", "localhost", "127.0.0.1")


def _allowed_email_set(raw: str) -> frozenset[str]:
    """Parse a comma-separated signup allowlist into normalized addresses."""
    return frozenset(part.strip().lower() for part in raw.split(",") if part.strip())


def _allowed_domain_set(raw: str) -> frozenset[str]:
    """Parse a comma-separated allowlist into normalized domains; a leading `@` is
    tolerated so `@acme.io` doesn't silently never match.
    """
    return frozenset(
        part.strip().lower().lstrip("@") for part in raw.split(",") if part.strip().lstrip("@")
    )


#: Iceberg survives twice the rows the UC frame lane does on the reference 2 GiB worker (the
#: measured curve is in the perf baseline) — so its cap tracks the shared one at this ratio.
ICEBERG_SCAN_ROW_RATIO = 2


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        # App config lives in .env.app; the root .env is compose/infra-only and NOT read here — the
        # split keeps infra keys from tripping extra=forbid (#209).
        env_file=".env.app",
        env_file_encoding="utf-8",
        extra="forbid",
        case_sensitive=False,
        # Each field's docstring is its operator-facing description, published as the
        # configuration reference by backend/scripts/export_docs_reference.py.
        use_attribute_docstrings=True,
    )

    environment: Literal["dev", "staging", "prod"] = "dev"
    """Deployment tier. `prod` hides the interactive API docs (`/docs`, `/redoc`, `/openapi.json`);
    the dev sign-in bypass is honoured only with `dev`.
    """
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    """Minimum level of the structured logs every service writes."""

    # Real URL (with password) comes from the environment; this default is only a credential-less
    # placeholder for the no-env case.
    database_url: str = Field(default="postgresql+psycopg2://localhost:5432/dataq")
    """SQLAlchemy URL of DataQ's own PostgreSQL database. It carries the password, so inject it from
    your secret manager; the default has no credential and only suits a local database.
    """
    redis_url: str = Field(default="redis://localhost:6379/0")
    """Redis URL of the Celery broker. It holds no state you need to keep."""

    applicationinsights_connection_string: str | None = None
    """Azure Application Insights connection string. Set, logs, traces and any enabled metrics
    export there; it can run beside the OTLP exporter.
    """

    # Generic OTLP/HTTP exporter endpoint (#589), base-endpoint semantics; may be set alongside the
    # Azure exporter.
    otel_exporter_otlp_endpoint: str | None = None
    """Base URL of an OTLP/HTTP collector (the signal paths are appended). Set, logs, traces and any
    enabled metrics export there.
    """

    # Product-usage telemetry (ADR 0050): the operator's gate, beside the admin's stored opt-in.
    # `file` appends OTel-shaped JSON lines to TELEMETRY_FILE_PATH; `otlp` exports usage metrics +
    # log events through the exporters above (OTLP endpoint and/or App Insights).
    telemetry_sink: Literal["off", "file", "otlp"] = "off"
    """Where product-usage telemetry goes, once an admin also opts in from the app. `off` sends
    nothing; `file` appends JSON lines to `TELEMETRY_FILE_PATH`; `otlp` exports through the
    exporters above. Refuses to boot if the chosen sink has nowhere to deliver.
    """
    telemetry_file_path: str = ""
    """File the `file` telemetry sink appends to. Required when `TELEMETRY_SINK=file`."""
    telemetry_export_interval_s: int = Field(default=60, ge=1, le=3600)
    """Seconds between usage-telemetry exports."""

    # Platform metrics (ADR 0055): the operator's switch alone, exported through the exporters
    # above. The interval is both the export interval and the API's snapshot refresh.
    platform_metrics_enabled: bool = False
    """Export platform metrics over the configured exporters. Needs an OTLP endpoint or Application
    Insights, or the app refuses to boot.
    """
    platform_metrics_interval_s: int = Field(default=60, ge=5, le=3600)
    """Seconds between platform-metric exports; also how often the API refreshes the snapshot it
    reports.
    """

    # OpenLineage emission (ADR 0034, #758) — dark by default.
    openlineage_url: str | None = None
    """OpenLineage endpoint DataQ posts run events to. Unset, nothing is emitted."""
    openlineage_disabled: bool = False
    """Turn OpenLineage emission off even when a transport is configured."""

    # Lineage catalog pull (ADR 0034, #762) — dark by default; only `marquez` is implemented.
    lineage_provider: str = ""
    """Lineage catalog DataQ pulls from. Only `marquez` is implemented; empty turns the pull off."""
    marquez_url: str | None = None
    """Marquez API base URL. Required with `LINEAGE_PROVIDER=marquez`."""

    # Warehouse-native lineage pull (ADR 0034, #858) — on by default (asset-first: lineage is a
    # baseline capability, not an add-on). Queries ACCOUNT_USAGE / system.access; set false if the
    # principal lacks those grants and the daily refresh should no-op instead of erroring per run.
    warehouse_lineage_enabled: bool = True
    """Pull lineage from the warehouses themselves (Snowflake `ACCOUNT_USAGE`, Databricks
    `system.access`) once a day. Set false when the connection's principal lacks those grants, so
    the refresh does nothing instead of failing.
    """

    # Classification propagation through column lineage (#1710): a column whose recorded upstream
    # column is tagged sensitive is masked too. Additive-only (never un-masks); false opts out.
    lineage_classification_propagation: bool = True
    """Mask a column whose recorded upstream column is tagged sensitive. It only ever adds masking;
    false turns propagation off.
    """

    # Snowflake GET_LINEAGE seeds walked per refresh (#892) — a latency/cost bound.
    warehouse_lineage_max_seeds: int = 500
    """Most tables one Snowflake lineage refresh walks, a bound on its latency and cost."""
    # COLUMN-domain GET_LINEAGE seeds per refresh (#2106): one call per column of each edge whose
    # column grain nothing else recorded (views and dynamic tables). 0 disables the pass.
    warehouse_lineage_max_column_seeds: int = Field(default=300, ge=0)
    """Most column-level lineage lookups one Snowflake refresh makes, for views and dynamic tables
    whose column lineage nothing else recorded. 0 skips that pass.
    """

    # Hours after which a warehouse lineage source shows STALE independent of error state (#1091) —
    # catches a refresh loop that silently STOPS. 0 disables.
    lineage_stale_after_hours: int = 48
    """Hours after which a warehouse lineage source shows as stale even without an error, which
    catches a refresh that silently stopped. 0 disables.
    """

    # Workspace-wide poll-staleness alert (#1052), derived from DB writes and checked from the API
    # process, NOT the worker.
    poll_staleness_alert_after_s: int = 1800
    """Seconds without a successful orchestration poll before the workspace alerts. Checked by the
    API process. 0 disables.
    """

    # Pipeline-baseline alert (#1653): a bound pipeline whose latest successful run is this many
    # standard deviations from its recent runs' duration, or that is overdue. 0 disables those
    # two; a failed run still alerts (#3097).
    pipeline_baseline_z_threshold: float = Field(default=3.0, ge=0)
    """Standard deviations from its recent runs' duration at which a bound pipeline's successful run
    alerts, as it does when the pipeline is overdue. 0 turns both off; a failed run still alerts.
    """

    # How far back a #1186 trigger_env_near_miss row counts as "current" (#1199).
    trigger_env_near_miss_recent_hours: int = Field(default=48, ge=0)
    """Hours an orchestration event that matched a binding in every way but its environment stays
    flagged in workspace health.
    """

    # Declared data-residency jurisdiction (G4/#434) — a DECLARATION, not an enforcement (the IaC
    # pins reality).
    deployment_region: str = ""
    """The data-residency jurisdiction you declare, shown on the admin deployment-posture page. A
    declaration only: your infrastructure decides where data actually lives.
    """

    sample_failures_retention_days: int = 30
    """Days stored failing-row samples are kept; a daily sweep then scrubs them and keeps the result
    and its metric. 0 or less keeps them forever.
    """

    # Zero-sample privacy mode (#1676): when True, no failing-row sample is ever
    # PERSISTED — `_build_result` forces `sample_failures` null and drops the
    # monitor "provoking cell" (`unparsed_value`, #989) at write time, so every
    # downstream reader (results API, alerts, MCP) inherits the suppression for
    # free rather than needing its own gate.
    #
    # This is the FAIL-SAFE FLOOR, not the whole answer (#1887): the effective
    # state is this OR the `privacy_settings` row, so a deployment can pin the
    # mode on here and an admin can additionally turn it on from the app, but
    # never off. Read it through `privacy_settings_service.zero_sample_mode`,
    # never directly — a test enforces that.
    privacy_zero_sample_mode: bool = False
    """Never store a failing-row sample or the value that provoked a monitor. True pins the mode on;
    an admin can also turn it on in the app, but cannot turn off what this pins.
    """

    # Audit-log retention (ADR 0041 §2.7).
    audit_retention_days: int = 365
    """Days audit-log entries are kept before the retention sweep removes them."""

    # Audit hash-chain external anchor (ADR 0041 §9 / #1460) — dark by default, same
    # posture as LINEAGE_PROVIDER: the chain is computed either way, only the anchor
    # publish is gated.
    tamper_anchor: Literal["none", "webhook", "object_lock"] = "none"
    """Where the head of the audit hash chain is published so tampering can be proved. `none`
    computes the chain without publishing it; `webhook` posts each head to a URL; `object_lock`
    writes it as a write-once object.
    """
    tamper_anchor_webhook_url: str = ""
    """URL each chain head is posted to. Required with `TAMPER_ANCHOR=webhook`."""
    tamper_anchor_webhook_secret: str = ""
    """Key that signs each webhook post. A secret: inject it from your secret manager. Required with
    `TAMPER_ANCHOR=webhook`.
    """
    # "object_lock" (#2310) writes each head as a WORM object: S3 Object Lock (AWS or an
    # S3-compatible store such as MinIO) or an Azure immutable blob. The credential is read
    # from the SecretStore under TAMPER_ANCHOR_OBJECT_LOCK_SECRET_NAME — the S3 secret access
    # key, or the Azure SAS token / service-principal client secret — never from the env.
    tamper_anchor_object_lock_provider: Literal["s3", "azure"] = "s3"
    """Write-once store for `object_lock`: S3 Object Lock (AWS or an S3-compatible store) or an
    Azure immutable blob.
    """
    #: S3 bucket or Azure container.
    tamper_anchor_object_lock_bucket: str = ""
    """S3 bucket or Azure container that holds the anchors. Required with `object_lock`."""
    tamper_anchor_object_lock_prefix: str = "audit-anchors"
    """Object-name prefix for the anchors. Must not be blank."""
    tamper_anchor_object_lock_retention_days: int = 365
    """Days each anchor object is locked. At least 1."""
    #: S3: COMPLIANCE (nobody can shorten it) or GOVERNANCE (a principal holding
    #: s3:BypassGovernanceRetention can). Azure: Locked or Unlocked immutability policy.
    tamper_anchor_object_lock_mode: Literal["COMPLIANCE", "GOVERNANCE"] = "COMPLIANCE"
    """Lock strength. S3: `COMPLIANCE` (nobody can shorten it) or `GOVERNANCE` (a principal with
    `s3:BypassGovernanceRetention` can). Azure: a locked or unlocked immutability policy.
    """
    tamper_anchor_object_lock_secret_name: str = ""
    """Secret-store key holding the store's credential: the S3 secret access key, or the Azure SAS
    token or service-principal client secret. Required with `object_lock`.
    """
    # S3-only.
    tamper_anchor_object_lock_access_key_id: str = ""
    """S3 access key id. Required with the `s3` provider."""
    tamper_anchor_object_lock_region: str = ""
    """S3 region. Required with the `s3` provider unless an endpoint URL is set."""
    tamper_anchor_object_lock_endpoint_url: str = ""
    """Endpoint of an S3-compatible store such as MinIO. Empty uses AWS."""
    tamper_anchor_object_lock_addressing_style: S3AddressingStyle = "auto"
    """S3 addressing: `path`, `virtual`, or `auto` to let the client choose."""
    # Azure-only.
    tamper_anchor_object_lock_account_url: str = ""
    """Azure storage account URL (`https://…`). Required with the `azure` provider."""
    tamper_anchor_object_lock_auth_type: Literal["sas", "service_principal"] = "sas"
    """How DataQ authenticates to Azure storage: a SAS token or a service principal."""
    tamper_anchor_object_lock_tenant_id: str = ""
    """Azure tenant id. Required with `service_principal` auth."""
    tamper_anchor_object_lock_client_id: str = ""
    """Azure client id. Required with `service_principal` auth."""
    #: Azure-only: additionally place a legal hold on each anchor blob.
    tamper_anchor_object_lock_legal_hold: bool = False
    """Azure only: also place a legal hold on each anchor blob."""

    # OTP-code retention sweep (#1136) — hygiene.
    otp_codes_retention_hours: int = 24
    """Hours used and expired sign-in codes are kept before the sweep deletes them."""
    # Days a sign-in session row is kept after it expired or was revoked (#2825); the daily
    # sweep then deletes it. ``<= 0`` disables the sweep.
    auth_sessions_retention_days: int = 7
    """Days a sign-in session is kept after it expired or was revoked; a daily sweep then deletes
    it. 0 or less keeps them.
    """

    # In-app notification feed retention (#1687): one row per recipient per alerted run, read
    # or not; the run and incident rows stay the record. Non-positive = never purge.
    notifications_retention_days: int = 90
    """Days in-app notifications are kept, read or not. 0 or less keeps them forever."""

    # LLM invocation retention (#2824): the model's output and the request's free text are
    # cleared after this many days (a narrative waits while its incident is active); the row,
    # the audit and cost record, is deleted after `audit_retention_days`. Non-positive = never.
    llm_content_retention_days: int = 90
    """Days before an LLM request's free text and the model's output are cleared (a narrative waits
    while its incident is active). The row itself, the audit and cost record, follows
    `AUDIT_RETENTION_DAYS`. 0 or less keeps the content.
    """

    # Stuck-run reaper (#309).
    stuck_run_threshold_minutes: int = 60
    """Minutes after which a run still not finished is failed as stuck."""
    # A `queued` run no worker has picked up, failed sooner than the threshold above, and only
    # while the broker holds no message at all: past this its task was lost with the broker.
    # A backlog defers it to `stuck_run_threshold_minutes`. Non-positive = off.
    stuck_queued_run_threshold_minutes: int = 30
    """Minutes after which a queued run no worker has picked up is failed, but only while the broker
    holds no message at all (its task was lost). A backlog waits for `STUCK_RUN_THRESHOLD_MINUTES`
    instead. 0 or less turns this off.
    """

    # llm_invocations reaper (#1644): pending covers a lost dispatch (API died before
    # send_task, or the broker dropped the message). `llm_invoke` has its own Celery
    # queue (#1777) so it no longer waits behind a `run_suite` backlog to be PULLED —
    # but queue separation adds no execution slot, so a burst of llm_invoke dispatches
    # (or a mid-rollout window where the worker isn't yet consuming the new queue) can
    # still leave one queued past a tight threshold; 15m was measured against
    # dispatch-loss alone and false-killed a merely-queued request, hence the margin.
    # Running covers a worker SIGKILL/OOM mid-provider-call —
    # 10m was margin above ONLY the 120s provider timeout, but `execute_invocation`
    # marks `running` before the kind builder runs, and the check-suggestion builder
    # does live warehouse work (list_columns + a full profile) inside that window; a
    # cold/suspended warehouse resume plus a wide table's profile plus the provider's
    # own worst case (120s timeout x up to 2 attempts, `max_retries=1`) can plausibly
    # cross 10m for a healthy call (#1726). Both are still heuristics, not proof of
    # death — see `_PENDING_REAP_REASON`/`_RUNNING_REAP_REASON` in `llm_service.py`,
    # which admit the ambiguity rather than assert a cause neither reap can verify.
    llm_invocation_pending_threshold_minutes: int = 30
    """Minutes after which an LLM request no worker has started is failed as lost."""
    llm_invocation_running_threshold_minutes: int = 20
    """Minutes after which a started LLM request is failed as abandoned, for a worker killed
    mid-call.
    """
    # Recycle a prefork child past this RSS (KiB) so a large materialisation can't ratchet the
    # worker baseline (#755). 0 disables.
    worker_max_memory_per_child_kb: int = 1_500_000
    """Resident memory (KiB) past which a worker child is replaced after its task, so one large run
    cannot raise the worker's baseline for good. 0 disables.
    """
    # Prefork pool size. Celery's default is the HOST's core count, not the container's (#1790).
    # 2, not 4: four overlapping 1M-row flat-file runs were measured wanting ~3.1 GiB of child
    # resident memory against a 2 GiB worker — see "Worker concurrency and run admission" in
    # docs/site/architecture/perf-baseline.md.
    worker_concurrency: int = 2
    """Worker processes per worker container. Raise it only with the memory to match: the default
    fits a 2 GiB worker.
    """

    # Orphan-asset sweep (#770).
    asset_orphan_retention_days: int = 30
    """Days an asset that disappeared from its datasource is kept before the sweep removes it."""

    # Per-connection cap on tables synced per tick (#919).
    asset_inventory_max_tables: int = 2000
    """Most tables one connection's inventory sync records per sync."""
    # Automatic coverage (ADR 0047): the most tables one connection covers; each is a daily
    # warehouse query cost. 0 = no cap.
    auto_coverage_max_assets: int = Field(default=500, ge=0)
    """Most tables automatic coverage watches per connection; each costs a daily warehouse query. 0
    means no cap.
    """

    # Orphan-SECRET sweep (#1059): credential writes are outside the DB transaction, so a failure
    # can strand a vault entry forever.
    secret_orphan_grace_days: int = 30
    """Days a secret-store entry no connection references is left alone before the sweep reports or
    deletes it.
    """
    secret_orphan_purge: bool = False
    """Let the orphan-secret sweep delete what it finds. False only reports."""

    # Beat liveness watchdog (#904) — makes an "alive but doing nothing" worker exit so the platform
    # restarts it.
    beat_watchdog_stale_after_s: int = 600
    """Seconds without a scheduler heartbeat after which the worker and beat processes exit so the
    platform restarts them. 0 or less disables the watchdog.
    """
    beat_watchdog_interval_s: int = 60
    """Seconds between the watchdog's heartbeat checks."""

    azure_tenant_id: str | None = None
    """Entra ID tenant for Azure AD sign-in. With `AZURE_API_CLIENT_ID` it turns Azure AD sign-in
    on; cannot be combined with generic OIDC.
    """
    azure_api_client_id: str | None = None
    """Client id of the API app registration; tokens must be issued for it."""
    azure_spa_client_id: str | None = None
    """Client id of the SPA app registration the browser signs in with."""
    azure_api_scope: str = "user_impersonation"
    """Delegated scope the API app registration exposes and every token must carry."""

    # Allow guest (B2B) identities to authenticate; default off (the library's own secure default).
    azure_allow_guest_users: bool = False
    """Admit guest (B2B) identities from other tenants."""

    # Generic OIDC (ADR 0026 amendment): any standards-compliant issuer.
    oidc_issuer: str | None = None
    """Issuer URL of any standards-compliant OIDC provider (Cognito, Okta, Keycloak and others).
    Required with `OIDC_AUDIENCE`; cannot be combined with Azure AD.
    """
    oidc_audience: str | None = None
    """Audience tokens must carry, usually the SPA client id. Required with `OIDC_ISSUER`."""

    # App-side signup gate for generic OIDC (#1386) — without it the IdP's own registration policy
    # silently becomes DataQ's (the open Cognito pool incident).
    oidc_allowed_emails: str = ""
    """Comma-separated addresses allowed to sign in through OIDC. With both allowlists empty, every
    identity the issuer vouches for is admitted.
    """
    oidc_allowed_domains: str = ""
    """Comma-separated email domains allowed to sign in through OIDC (a leading `@` is accepted)."""

    # Role a NEW OIDC/AAD-provisioned user lands on (ADR 0033 decision 8, extended to OIDC after
    # #1386's domain allowlist).
    auth_oidc_default_role: Literal["member", "viewer"] = "member"
    """Workspace role a new Azure AD or OIDC user starts with."""

    auth_dev_bypass: bool = False
    """Sign everyone in as a local admin with no credential. For contributors only: refused outside
    `ENVIRONMENT=dev` and beside any real sign-in mode.
    """

    # Browser origins allowed cross-origin; empty = none (same-origin needs none).
    cors_allow_origins: str = ""
    """Comma-separated browser origins allowed to call the API cross-origin. Empty allows none; the
    bundled frontend is same-origin and needs none.
    """

    # Public base URL (scheme+host, no trailing slash) for webhook-config display (#490) and alert
    # deep links (#416).
    public_base_url: str = ""
    """The deployment's public URL (scheme and host, no trailing slash), used for links in alerts
    and the webhook URLs the app displays.
    """

    # ── Rate limiting (#725, ADR 0035) ─────────────────────────────────────── Fixed-window (60s)
    # throttle on every public surface, keyed per sha256(bearer) or client-IP.
    rate_limit_enabled: bool = True
    """Throttle every public endpoint in fixed 60-second windows."""
    rate_limit_authenticated_per_minute: int = 300  # per sha256(bearer) bucket
    """Requests per minute for one bearer token."""
    rate_limit_unauthenticated_per_minute: int = 120  # per client-IP bucket
    """Requests per minute for one client address with no bearer token."""
    rate_limit_webhook_per_minute: int = (
        120  # per provider + client-IP bucket on /api/v1/orchestration/events/* (#785)
    )
    """Orchestration webhook calls per minute for one provider from one client address."""
    rate_limit_webhook_ip_per_minute: int = (
        240  # per-IP ceiling across ALL webhook buckets from one IP (#785)
    )
    """Orchestration webhook calls per minute from one client address, across every provider."""
    rate_limit_auth_per_minute: int = (
        10  # per-IP bucket for /api/v1/auth/* (#1127), checked before the bearer
        # branch so a token can't dodge it; per-email counters are service-level.
    )
    """Sign-in requests (`/api/v1/auth/*`) per minute from one client address, counted before any
    token is looked at.
    """
    rate_limit_llm_per_minute: int = (
        10  # per-principal LLM mutations (ADR 0042) — each one is an outbound model call
    )
    """LLM requests per minute for one user; each is an outbound model call."""
    rate_limit_llm_ip_per_minute: int = (
        30  # per-IP ceiling across all llm buckets — the rotated-token backstop
    )
    """LLM requests per minute from one client address, across every user."""
    rate_limit_ip_per_minute: int = (
        1200  # per-IP ceiling across all bearer buckets (rotated-token backstop)
    )
    """Requests per minute from one client address, across every token it uses."""
    rate_limit_telemetry_per_minute: int = (
        60  # per-principal browser usage-event reports (ADR 0050); shares the per-IP ceiling
    )
    """Browser usage-event reports per minute for one user."""
    rate_limit_xff_trusted_hops: int = (
        1  # count of trusted proxies appending XFF; pick entry hops-from-right
    )
    """Proxies in front of the API that append to `X-Forwarded-For`; the client address is read that
    many entries from the right.
    """
    # Per-IP buckets key on a PREFIX, not the full address (#789): rotating NAT/proxy pools spread a
    # burst across many /32s. /32 and /128 disable grouping.
    rate_limit_ipv4_prefix: int = Field(default=24, ge=8, le=32)
    """IPv4 prefix length the per-address limits group by, so a rotating proxy pool shares one
    bucket. 32 counts each address alone.
    """
    rate_limit_ipv6_prefix: int = Field(default=64, ge=32, le=128)
    """IPv6 prefix length the per-address limits group by. 128 counts each address alone."""

    # ── Scale-aware execution (#595, G-b) ──────────────────────────────────── Hard caps on what a
    # run may materialise, checked by a cheap probe BEFORE the read.
    run_max_scan_bytes: int = Field(default=134_217_728, ge=0)
    """Largest flat-file read (bytes) one run may load, checked before the read; a larger run fails
    fast. 0 disables.
    """
    run_max_scan_rows: int = Field(default=1_500_000, ge=0)
    """Most rows one run may load into memory, checked before the read. 0 disables."""
    # Iceberg's own row cap (#1328). Unset = `run_max_scan_rows` x the measured ratio below, so an
    # operator who lowers or disables the shared cap moves Iceberg with it.
    run_max_scan_rows_iceberg: int | None = Field(default=None, ge=0)
    """Iceberg's own row cap. Unset, it is twice `RUN_MAX_SCAN_ROWS`, so lowering or disabling the
    shared cap moves it too. 0 disables.
    """
    # The width-aware bound on the UC frame lane (#2087) and the Iceberg snapshot read (#2949):
    # estimated resident bytes of the frame, rows x per-column cost. 1.25 GiB leaves a 2 GiB
    # worker ~400 MiB over its ~360 MiB baseline.
    run_max_frame_bytes: int = Field(default=1_342_177_280, ge=0)
    """Largest in-memory frame (estimated bytes, rows times per-column cost) a Unity Catalog
    frame read or an Iceberg read may build. 0 disables.
    """
    # GX validations in one process run one at a time (#2204); a dry-run waits this long for
    # the one in flight before answering 503.
    gx_context_wait_seconds: float = Field(default=30.0, gt=0)
    """Seconds a dry-run waits for another validation in the same process to finish before answering
    503.
    """

    # ── Worker memory admission control (#1998) ─────────────────────────────── The caps above
    # bound ONE run's read; this bounds the SUM across the prefork children of one worker
    # container. 1 GiB = RUN_MAX_SCAN_BYTES x the CSV expansion factor, i.e. exactly one
    # at-the-cap full-load flat-file run in flight at a time. 0 disables admission entirely.
    run_admission_budget_bytes: int = Field(default=1_073_741_824, ge=0)
    """Memory budget (bytes) shared by the runs in flight on one worker container; a run that would
    exceed it waits. 0 disables admission.
    """
    # Measured store-bytes -> worker-RSS expansion (docs/site/architecture/perf-baseline.md,
    # "Store bytes to worker memory").
    run_admission_expansion_csv: float = Field(default=8.0, gt=0)
    """Worker memory per stored byte of CSV, used to price a flat-file run against the budget."""
    run_admission_expansion_parquet: float = Field(default=9.0, gt=0)
    """Worker memory per stored byte of Parquet."""
    # JSON (#1677): the worst measured JSON/CSV ratio (JSON Lines on the 2 GiB rig, 0.76)
    # x the CSV factor, rounded up. JSON text is ~2.4x a CSV of the same rows, so it
    # expands LESS per byte even though it costs more per row.
    run_admission_expansion_json: float = Field(default=6.5, gt=0)
    """Worker memory per stored byte of JSON."""
    run_admission_expansion_default: float = Field(default=9.0, gt=0)
    """Worker memory per stored byte of any other format."""
    # A sampled flat-file read, priced per row with no probe. UC and Iceberg price rows by type
    # instead. Both row prices cover every measured shape up to 20 columns on the 2 GiB rig.
    run_admission_row_bytes: int = Field(default=4096, gt=0)
    """Worker memory per row of a sampled flat-file read."""
    # Each side row of a comparison: both sides read in full, joined on the key.
    run_admission_comparison_row_bytes: int = Field(default=2048, gt=0)
    """Worker memory per row of each side of a comparison check."""
    # A reservation outlives the child holding it by at most this long: an OOM SIGKILL never
    # runs the release, so the lease is what frees the budget.
    run_admission_lease_seconds: int = Field(default=1800, gt=0)
    """Seconds a run's memory reservation lasts if its process dies without releasing it."""
    # Deliberately well under `stuck_run_threshold_minutes` — a waiting run must proceed long
    # before the reaper would call it stuck.
    run_admission_max_wait_seconds: int = Field(default=600, ge=0)
    """Seconds a run waits for budget before it fails. Keep it well under
    `STUCK_RUN_THRESHOLD_MINUTES`.
    """
    run_admission_retry_seconds: int = Field(default=15, gt=0)
    """Seconds between a waiting run's attempts to reserve budget."""

    # UC SQL pushdown (#1532).
    uc_sql_pushdown: bool = True
    """Run Unity Catalog checks as SQL on the warehouse. False reads the table into the worker
    instead.
    """

    # Wall-clock limit on ONE query DataQ sends a SQL datasource (#2496), applied through each
    # engine's own mechanism. Under `stuck_run_threshold_minutes`, so a slow query fails its run
    # with a timeout before the reaper would call the run stuck. Positive: no engine is unbounded.
    datasource_query_timeout_s: int = Field(default=1800, ge=1, le=86_400)
    """Longest one query to a SQL datasource may run (seconds), applied through each engine's own
    mechanism. A lower limit the database user already has is kept, except on Redshift.
    """

    # Row cap per comparison side (ADR 0015) — a memory guardrail: both sides materialise for the
    # diff; over-cap fails fast, never a truncated diff.
    comparison_max_rows: int = 100_000
    """Most rows each side of a comparison check may have; a larger side fails the check rather than
    diffing a truncated table.
    """

    # ── Batch-target preview budget (#1243) ─────────────────────────────────── The batch-preview
    # endpoint lists the live store synchronously in the API process's threadpool, so it needs a
    # much tighter budget than the run path's own `flatfile._BATCH_LISTING_MAX` (500k, worker-only).
    # Whichever bound is hit first ends the scan; the response then says `truncated` rather than
    # raising, since a preview is a hint, not an authoritative answer.
    batch_preview_max_objects: int = Field(default=2000, ge=1)
    """Most objects the batch-target preview lists before it stops and reports a truncated result.
    """
    batch_preview_max_seconds: float = Field(default=3.0, gt=0, le=60)
    """Longest the batch-target preview lists for, in seconds."""

    # Workspace-admin allowlist, matched case-insensitively against the IdP email (a generic
    # identity attribute — no Azure claim read, ADR 0010/0013).
    workspace_admin_emails: str = ""
    """Comma-separated sign-in emails that are always workspace admins, matched case-insensitively.
    """

    # Host values the FastMCP transport guard accepts on /mcp (#728) — configurable so non-ACA
    # deployments aren't hardcoded out (ADR 0010/0013).
    mcp_allowed_hosts: str = ""
    """Comma-separated `Host` values the `/mcp` endpoint accepts (`*.` wildcards allowed). Empty
    accepts `*.azurecontainerapps.io`, `api`, `localhost` and `127.0.0.1`.
    """

    # 'redis' is REMOVED (ADR 0039) but stays in the Literal for one cycle so `_build_store` can
    # answer with a migration path instead of a bare parse error.
    secret_store: Literal["env", "openbao", "redis", "azure_key_vault", "aws_secrets_manager"] = (
        "env"  # noqa: S105 — mode selector, not a password
    )
    """Where connection credentials and webhook keys are kept. `env` reads them from environment
    variables and suits local development only. `redis` was removed and refuses to boot.
    """
    azure_key_vault_url: str | None = None
    """Vault URL. Required with `SECRET_STORE=azure_key_vault`."""

    # AWS Secrets Manager: region/credentials resolve ambiently from the task's IAM role.
    aws_secrets_manager_prefix: str = "dataq/"
    """Name prefix for DataQ's secrets in AWS Secrets Manager; must not be empty. Region and
    credentials come from the task's IAM role.
    """

    # OpenBao / Vault KV v2 (ADR 0039) — the contract is the API, not the vendor.
    openbao_addr: str | None = None
    """OpenBao or Vault address (`http://` or `https://`). Required with `SECRET_STORE=openbao`."""
    # Phase-1 auth token — a secret, never logged (the logger-level redactor covers `token` keys and
    # bare token shapes).
    openbao_token: str | None = None
    """OpenBao token. A secret: inject it from your platform. Required with `openbao` unless AppRole
    is set.
    """
    # KV v2 mount point (`secret` is the dev-mode mount).
    openbao_mount: str = "secret"
    """KV v2 mount point. Must not be empty."""
    # AppRole auth (ADR 0039 phase 2, #1054).
    openbao_role_id: str | None = None
    """AppRole role id. Set with `OPENBAO_SECRET_ID` to authenticate by AppRole instead of a token.
    """
    openbao_secret_id: str | None = None
    """AppRole secret id. A secret. Set with `OPENBAO_ROLE_ID`."""
    # PEM CA bundle for an `https://` OPENBAO_ADDR whose certificate chains to a private CA.
    # Used instead of the system trust store; unset verifies against the system store.
    openbao_ca_bundle: str | None = None
    """PEM CA bundle for an `https://` vault whose certificate chains to a private CA. Unset uses
    the system trust store. The file must exist.
    """

    # SecretStore KEY names for the webhook secrets (ADR 0006/0007/0029) — never the secret values.
    adf_webhook_secret_name: str = "adf-webhook-secret"  # noqa: S105 — KV key name, not a secret
    """Secret-store key of the Azure Data Factory webhook token."""
    airflow_webhook_secret_name: str = "airflow-webhook-secret"  # noqa: S105 — KV key name
    """Secret-store key of the Airflow callback HMAC key."""
    dbt_webhook_secret_name: str = "dbt-webhook-secret"  # noqa: S105 — KV key name
    """Secret-store key of the dbt callback HMAC key."""
    # How long a REGENERATED webhook secret's previous value keeps working (#1701), so the
    # provider-side update is not a race. 0 revokes the old value immediately.
    webhook_secret_grace_minutes: int = 15
    """Minutes a regenerated webhook secret's previous value keeps working, so updating the provider
    is not a race. 0 revokes it at once.
    """
    # An alert webhook (e.g. Azure Monitor's firedDateTime) older than this, or dated in the
    # future, is acknowledged but starts no poll: replay protection (#2311). The 10-minute poll
    # still picks the run up.
    orchestration_alert_max_age_minutes: int = Field(default=60, ge=1)
    """An alert webhook dated older than this, or in the future, is acknowledged but starts no poll
    (replay protection). The regular poll still finds the run.
    """

    # SecretStore key for the workspace Teams webhook URL (token-bearing, so it lives in the
    # SecretStore).
    teams_webhook_secret_name: str | None = None
    """Secret-store key of the workspace's Microsoft Teams webhook URL."""

    # SSRF allowlist (host suffixes) for the per-suite Teams webhook URL, which a suite editor
    # supplies and the server POSTs.
    teams_webhook_allowed_hosts: str = "webhook.office.com,logic.azure.com"
    """Comma-separated host suffixes a Teams webhook URL may point at; any other host is refused."""

    # SecretStore key for the workspace Slack webhook URL; same shape/policy as Teams.
    slack_webhook_secret_name: str | None = None
    """Secret-store key of the workspace's Slack webhook URL."""
    # SSRF allowlist for the Slack webhook host.
    slack_webhook_allowed_hosts: str = "hooks.slack.com"
    """Comma-separated host suffixes a Slack webhook URL may point at."""

    # ── Email (SMTP) alerting ──────────────────────────────────────────────── The transport needs
    # email_username + email_password_secret_name; email_to is only the workspace fallback list.
    email_smtp_host: str = "smtp.gmail.com"
    """SMTP relay for alert email. The mailer sends once `EMAIL_USERNAME` and
    `EMAIL_PASSWORD_SECRET_NAME` are set; a suite's recipients come from the suite, a linked email
    channel or `EMAIL_TO`.
    """
    email_smtp_port: int = 587
    """SMTP port for alert email."""
    email_username: str | None = None
    """SMTP user for alert email."""
    email_from: str | None = None  # defaults to email_username when unset
    """Sender address for alert email. Unset uses `EMAIL_USERNAME`."""
    email_to: str = ""
    """Comma-separated workspace recipients: alert email for a suite with no recipients of its own,
    and connection-health email, which goes only here. Empty, a suite needs its own recipients or a
    linked email channel.
    """
    email_password_secret_name: str | None = None
    """Secret-store key of the alert mailer's SMTP password."""

    # ── Email OTP sign-in (ADR 0032, #734) ─────────────────────────────────── A DELIBERATELY
    # SEPARATE block from the `EMAIL_*` alert mailer above.
    auth_email_smtp_host: str | None = None
    """SMTP relay that sends sign-in codes. Separate from the alert mailer. Email OTP sign-in is on
    when this block is complete and an allowlist is set; a half-set block refuses to boot.
    """
    auth_email_smtp_port: int = _DEFAULT_AUTH_EMAIL_SMTP_PORT
    """SMTP port for sign-in codes. Blank means the default."""
    auth_email_username: str | None = None
    """SMTP user for sign-in codes."""
    auth_email_from: str | None = None
    """Sender address of sign-in codes."""
    # SecretStore *key* holding the SMTP password — never the password.
    auth_email_password_secret_name: str | None = None
    """Secret-store key of the sign-in mailer's SMTP password."""
    # Short: the send runs on a Celery worker (send_otp_code), so a hung relay must fail fast
    # rather than hold a worker slot for the connect default (minutes).
    auth_email_timeout_seconds: float = Field(default=5.0, gt=0, le=60)
    """Seconds the sign-in mailer waits on the relay before failing."""

    # SMTP transport variant (#1146). "implicit" = SMTPS (:465, TLS from first byte — calling
    # starttls() there is the #1146 failure). "none" is a deliberate plaintext downgrade.
    auth_email_tls_mode: AuthEmailTlsMode = _DEFAULT_AUTH_EMAIL_TLS_MODE
    """TLS for the sign-in mailer: `starttls` (port 587), `implicit` (SMTPS, port 465) or `none`
    (plaintext, a deliberate downgrade). Blank means the default.
    """

    # PEM CA bundle for the OTP mailer only (#1146).
    auth_email_ca_bundle: str | None = None
    """PEM CA bundle for a relay whose certificate chains to a private CA. Unset uses the system
    trust store. The file must exist.
    """

    # Per-ADMIN cap on POST /admin/auth-email/test, fixed 10-min window (#1147): every call opens a
    # real SMTP connection, and hammering the relay can get the REAL sign-in mailer blocked.
    admin_email_preflight_per_10min: int = Field(default=3, ge=0)
    """Mailer tests one admin may send per 10 minutes; each opens a real SMTP connection."""

    # Mandatory signup gating (ADR 0032 decision 5) — eligible iff email or domain listed.
    auth_otp_allowed_emails: str = ""
    """Comma-separated addresses that may sign up with a code. There is no open registration: with
    both allowlists empty, OTP sign-in refuses to boot.
    """
    auth_otp_allowed_domains: str = ""
    """Comma-separated email domains that may sign up with a code (a leading `@` is accepted)."""

    # Role a JIT-provisioned OTP signup lands on (ADR 0033 decision 8).
    auth_otp_default_role: Literal["member", "viewer"] = "member"
    """Workspace role a new OTP user starts with."""

    # Fixed session horizon, no refresh pair (ADR 0032 decision 3); bounded so no deployment can
    # mint a de-facto immortal browser credential.
    auth_session_ttl_hours: int = Field(default=24, ge=1, le=720)
    """Hours a browser sign-in session lasts. There is no refresh: the user signs in again."""

    # `Secure` on the session cookie.
    auth_session_cookie_secure: bool | None = None
    """Set `Secure` on the session cookie. Unset or blank infers it from `X-Forwarded-Proto` or the
    request scheme.
    """

    # Per-EMAIL OTP request cap, 10-min window (#1127) — the middleware can't see the body, so it
    # can't bound codes per mailbox.
    auth_otp_request_per_email_per_10min: int = Field(default=3, ge=0)
    """Codes one email address may request per 10 minutes."""

    # Constant-time latency FLOOR on otp/request (#1137): the uniform body closed enumeration but
    # the asymmetric work behind it re-opened a timing channel.
    auth_otp_request_min_seconds: float = Field(default=1.0, ge=0, le=30)
    """Least time a code request takes to answer, so its timing does not reveal whether an address
    is allowed.
    """

    # The same floor on otp/verify (#1141), own number: it hides DB-round-trip milliseconds, not
    # SMTP.
    auth_otp_verify_min_seconds: float = Field(default=0.5, ge=0, le=30)
    """Least time a code check takes to answer, for the same reason."""

    # Consecutive failed polls before an alert (#837); fires on the CROSSING only. 0 disables the
    # push (the health badge and #828 warning remain).
    orchestration_poll_failure_alert_threshold: int = 3
    """Consecutive failed polls of one orchestration provider before an alert; it fires once, when
    the count is crossed. 0 turns the alert off (the health badge remains).
    """

    # ── Snowflake probe (Week 1 exit-gate endpoint) ────────────────────────── All optional: unset
    # → the probe still dispatches a run, which fails-soft.
    probe_snowflake_account: str | None = None
    """Snowflake account for the probe endpoint (`POST /api/v1/_probe/snowflake-suite`), which seeds
    a probe connection and suite and runs it. Every probe setting is optional; unset, the run
    fails softly.
    """
    probe_snowflake_user: str | None = None
    """Snowflake user for the probe connection."""
    probe_snowflake_database: str | None = None
    """Database the probe reads."""
    probe_snowflake_schema: str | None = None
    """Schema the probe reads."""
    probe_snowflake_warehouse: str | None = None
    """Warehouse the probe runs on."""
    probe_snowflake_role: str | None = None
    """Role the probe connects as."""
    probe_snowflake_table: str | None = None
    """Table the probe checks."""
    probe_snowflake_secret_ref: str | None = None
    """Secret-store key of the probe connection's credential."""

    @property
    def workspace_admin_email_set(self) -> frozenset[str]:
        """Normalized admin emails; empty when unset → no admins (safe default)."""
        return frozenset(
            part.strip().lower() for part in self.workspace_admin_emails.split(",") if part.strip()
        )

    def is_admin_email(self, email: str | None) -> bool:
        """True iff `email` is allowlisted — the ONE normalization (strip + lower,
        null-safe) shared by the REST gate and `suite_authz`.
        """
        normalized = (email or "").strip().lower()
        return bool(normalized) and normalized in self.workspace_admin_email_set

    @property
    def iceberg_scan_row_cap(self) -> int:
        """The Iceberg row cap in force — its own setting, else the shared cap scaled by the
        measured ratio (3M at the 1.5M default; 0 stays 0, i.e. disabled)."""
        if self.run_max_scan_rows_iceberg is None:
            return self.run_max_scan_rows * ICEBERG_SCAN_ROW_RATIO
        return self.run_max_scan_rows_iceberg

    @property
    def cors_allow_origin_list(self) -> list[str]:
        """Parsed CORS origins (stripped, empties dropped). Empty → CORS off."""
        return [o.strip() for o in self.cors_allow_origins.split(",") if o.strip()]

    @property
    def mcp_allowed_host_list(self) -> list[str]:
        """Parsed MCP Host allowlist; empty → the ACA-shaped default. Read via this
        property, never the raw field.
        """
        parsed = [h.strip() for h in self.mcp_allowed_hosts.split(",") if h.strip()]
        return parsed or list(_MCP_DEFAULT_ALLOWED_HOSTS)

    @field_validator("auth_email_smtp_port", "auth_email_tls_mode", mode="before")
    @classmethod
    def _blank_email_transport_means_default(cls, value: object, info: ValidationInfo) -> object:
        """A BLANK port/TLS-mode env var means "default", not a boot-time parse error
        (#1150 — the local stack blanks the whole AUTH_EMAIL_* block from one
        switch). Neither field is in `_AUTH_EMAIL_REQUIRED`, so this never makes a
        partial block look complete.
        """
        if isinstance(value, str) and not value.strip():
            # .get(..., value) not [...]: an unmapped field would be a boot crash; falling through
            # to the ordinary parse error is the safer failure.
            return _AUTH_EMAIL_TRANSPORT_DEFAULTS.get(info.field_name or "", value)
        return value

    @field_validator("auth_session_cookie_secure", mode="before")
    @classmethod
    def _blank_cookie_secure_means_infer(cls, value: object) -> object:
        """An EMPTY `AUTH_SESSION_COOKIE_SECURE=` means "infer" — the documented
        blank in `.env.app.example` must not refuse to boot.
        """
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @property
    def auth_otp_allowed_email_set(self) -> frozenset[str]:
        """Normalized allow-listed OTP signup addresses."""
        return _allowed_email_set(self.auth_otp_allowed_emails)

    @property
    def auth_otp_allowed_domain_set(self) -> frozenset[str]:
        """Normalized allow-listed OTP signup domains."""
        return _allowed_domain_set(self.auth_otp_allowed_domains)

    @property
    def oidc_allowed_email_set(self) -> frozenset[str]:
        """Normalized allow-listed generic-OIDC signup addresses (#1386)."""
        return _allowed_email_set(self.oidc_allowed_emails)

    @property
    def oidc_allowed_domain_set(self) -> frozenset[str]:
        """Normalized allow-listed generic-OIDC signup domains (#1386)."""
        return _allowed_domain_set(self.oidc_allowed_domains)

    @property
    def oidc_allowlist_configured(self) -> bool:
        """True iff an app-side OIDC access gate is in force; False = every identity
        the issuer vouches for is admitted (see the field comment).
        """
        return bool(self.oidc_allowed_email_set or self.oidc_allowed_domain_set)

    @property
    def auth_email_configured(self) -> bool:
        """True iff the whole OTP mailer block is present (transport is possible)."""
        return not _missing_auth_email_vars(self)

    @property
    def otp_auth_configured(self) -> bool:
        """True iff email OTP sign-in is ON: complete mailer block AND a non-empty
        allowlist. The frontend twin is the nginx-injected DATAQ_AUTH_MODE (ADR
        0028); the two are kept in sync by docs + `_validate_otp_auth`.
        """
        return self.auth_email_configured and bool(
            self.auth_otp_allowed_email_set or self.auth_otp_allowed_domain_set
        )

    @property
    def azure_auth_configured(self) -> bool:
        return bool(self.azure_tenant_id and self.azure_api_client_id)

    @property
    def azure_api_scope_uri(self) -> str | None:
        if not self.azure_api_client_id:
            return None
        return f"api://{self.azure_api_client_id}/{self.azure_api_scope}"

    @property
    def generic_oidc_configured(self) -> bool:
        return bool(self.oidc_issuer and self.oidc_audience)

    @property
    def dev_bypass_allowed(self) -> bool:
        """Whether the dev-bypass identity may be minted at all — the predicate the
        auth mode ladder binds on, and the membership exemption (ADR 0043 decision 5).
        """
        return (
            self.environment == "dev"
            and self.auth_dev_bypass
            and not self.azure_auth_configured
            and not self.generic_oidc_configured
        )

    @property
    def dev_bypass_active(self) -> bool:
        """Whether dev bypass is the mode the ladder actually SELECTS.

        `dev_bypass_allowed` stays true on a stack that also configures email
        OTP — the ladder picks OTP there and never mints the bypass identity, so
        a check that exempted on `dev_bypass_allowed` alone would be off on the
        default local stack while looking enforced.
        """
        return self.dev_bypass_allowed and not self.otp_auth_configured

    @model_validator(mode="after")
    def _validate_generic_oidc(self) -> "Settings":
        """Reject a half-configured or ambiguous generic-OIDC setup at startup —
        never a silent fall-through to the next auth mode. Mutually exclusive with
        Azure: neither `core.auth` nor `mcp.auth` disambiguates two validators; OTP
        still layers on either (ADR 0032 decision 1).
        """
        issuer = (self.oidc_issuer or "").strip()
        audience = (self.oidc_audience or "").strip()
        if bool(issuer) != bool(audience):
            supplied, absent = (
                ("OIDC_ISSUER", "OIDC_AUDIENCE") if issuer else ("OIDC_AUDIENCE", "OIDC_ISSUER")
            )
            raise ValueError(f"{supplied} is set without {absent} — both are required together.")
        if issuer and audience:
            if not issuer.startswith(("http://", "https://")):
                raise ValueError(
                    f"OIDC_ISSUER must start with http:// or https:// (got {issuer!r})"
                )
            if self.azure_auth_configured:
                raise ValueError(
                    "OIDC_ISSUER/OIDC_AUDIENCE and AZURE_TENANT_ID/AZURE_API_CLIENT_ID are "
                    "mutually exclusive — configure one real-IdP auth mode, not both."
                )
        return self

    @model_validator(mode="after")
    def _validate_telemetry_sink(self) -> "Settings":
        """A sink that cannot deliver fails at boot, not silently: `file` needs a path, `otlp`
        needs an exporter target."""
        if self.telemetry_sink == "file" and not self.telemetry_file_path.strip():
            raise ValueError("TELEMETRY_SINK=file requires TELEMETRY_FILE_PATH")
        if self.telemetry_sink == "otlp" and not (
            self.otel_exporter_otlp_endpoint or self.applicationinsights_connection_string
        ):
            raise ValueError(
                "TELEMETRY_SINK=otlp requires OTEL_EXPORTER_OTLP_ENDPOINT or "
                "APPLICATIONINSIGHTS_CONNECTION_STRING"
            )
        return self

    @model_validator(mode="after")
    def _validate_platform_metrics(self) -> "Settings":
        if self.platform_metrics_enabled and not (
            self.otel_exporter_otlp_endpoint or self.applicationinsights_connection_string
        ):
            raise ValueError(
                "PLATFORM_METRICS_ENABLED requires OTEL_EXPORTER_OTLP_ENDPOINT or "
                "APPLICATIONINSIGHTS_CONNECTION_STRING"
            )
        return self

    @model_validator(mode="after")
    def _validate_secret_store(self) -> "Settings":
        """Reject an unusable secret-store config at STARTUP, not on first (lazy)
        use — otherwise the api boots healthy and dies mid-run in the worker,
        reported as a connection failure (the #954 shape). Gated on the selected
        mode so other modes carry no required fields.
        """
        # Local named without "secret": Ruff S105/Bandit B105 flag the literal comparison as a
        # hardcoded password.
        mode = self.secret_store
        if mode == "openbao":
            # .strip(): a whitespace-only value would pass truthiness and fail much later as "vault
            # unreachable", pointing at the network not the env file.
            role_id = (self.openbao_role_id or "").strip()
            secret_id = (self.openbao_secret_id or "").strip()
            if bool(role_id) != bool(secret_id):
                # Never fall back to the token on half an AppRole — a silent credential-path
                # downgrade is a security regression.
                supplied, absent = (
                    ("OPENBAO_ROLE_ID", "OPENBAO_SECRET_ID")
                    if role_id
                    else ("OPENBAO_SECRET_ID", "OPENBAO_ROLE_ID")
                )
                raise ValueError(
                    f"{supplied} is set without {absent} — AppRole auth needs both. "
                    "Set both, or neither and use OPENBAO_TOKEN."
                )
            # Collected, not short-circuited: report every missing var in one boot.
            missing = []
            if not (self.openbao_addr or "").strip():
                missing.append("OPENBAO_ADDR")
            if not role_id and not (self.openbao_token or "").strip():
                missing.append("OPENBAO_TOKEN (or OPENBAO_ROLE_ID + OPENBAO_SECRET_ID)")
            if missing:
                raise ValueError(f"SECRET_STORE='openbao' requires {' and '.join(missing)}")
            addr = (self.openbao_addr or "").strip()
            if not addr.startswith(("http://", "https://")):
                # httpx would report this as `openbao_unreachable` — a network diagnosis for a one-
                # word config typo.
                raise ValueError(f"OPENBAO_ADDR must start with http:// or https:// (got {addr!r})")
            if not self.openbao_mount.strip().strip("/"):
                # An empty mount builds `/v1//data/<name>`, which 404s every secret.
                raise ValueError("OPENBAO_MOUNT must not be empty")
        elif mode == "azure_key_vault" and not self.azure_key_vault_url:
            raise ValueError("SECRET_STORE='azure_key_vault' requires AZURE_KEY_VAULT_URL")
        elif mode == "aws_secrets_manager" and not self.aws_secrets_manager_prefix.strip():
            # An empty prefix collapses names onto the account's bare namespace.
            raise ValueError("AWS_SECRETS_MANAGER_PREFIX must not be empty")
        elif mode == "redis":
            raise ValueError(_REDIS_STORE_REMOVED)
        return self

    @model_validator(mode="after")
    def _validate_tamper_anchor(self) -> "Settings":
        """Same startup-not-mid-run reasoning as `_validate_secret_store`: an
        unusable anchor config should fail the boot, not the first purge.
        """
        if self.tamper_anchor == "webhook":
            missing = []
            if not self.tamper_anchor_webhook_url.strip():
                missing.append("TAMPER_ANCHOR_WEBHOOK_URL")
            if not self.tamper_anchor_webhook_secret.strip():
                missing.append("TAMPER_ANCHOR_WEBHOOK_SECRET")
            if missing:
                raise ValueError(f"TAMPER_ANCHOR='webhook' requires {' and '.join(missing)}")
            url = self.tamper_anchor_webhook_url.strip()
            if not url.startswith(("http://", "https://")):
                raise ValueError(
                    f"TAMPER_ANCHOR_WEBHOOK_URL must start with http:// or https:// (got {url!r})"
                )
        elif self.tamper_anchor == "object_lock":
            self._validate_object_lock_anchor()
        return self

    def _validate_object_lock_anchor(self) -> None:
        prefix = "TAMPER_ANCHOR_OBJECT_LOCK_"
        provider = self.tamper_anchor_object_lock_provider
        required = ["BUCKET", "SECRET_NAME"]
        if provider == "s3":
            required.append("ACCESS_KEY_ID")
            if not self.tamper_anchor_object_lock_endpoint_url.strip():
                required.append("REGION")
        else:
            required.append("ACCOUNT_URL")
            if self.tamper_anchor_object_lock_auth_type == "service_principal":
                required.extend(["TENANT_ID", "CLIENT_ID"])
        missing = [
            name
            for name in required
            if not str(getattr(self, f"tamper_anchor_object_lock_{name.lower()}")).strip()
        ]
        if missing:
            raise ValueError(
                f"TAMPER_ANCHOR='object_lock' with provider {provider!r} requires "
                + " and ".join(prefix + name for name in missing)
            )
        if self.tamper_anchor_object_lock_retention_days < 1:
            raise ValueError(f"{prefix}RETENTION_DAYS must be at least 1")
        if not self.tamper_anchor_object_lock_prefix.strip("/").strip():
            raise ValueError(f"{prefix}PREFIX must not be blank")
        if provider == "s3":
            try:
                normalize_endpoint_url(self.tamper_anchor_object_lock_endpoint_url)
            except ValueError as exc:
                raise ValueError(f"{prefix}ENDPOINT_URL: {exc}") from exc
        elif not self.tamper_anchor_object_lock_account_url.strip().startswith("https://"):
            raise ValueError(f"{prefix}ACCOUNT_URL must start with https://")

    @model_validator(mode="after")
    def _validate_otp_auth(self) -> "Settings":
        """Refuse to boot on a HALF-configured OTP block (ADR 0032 decision 2): the
        anti-enumeration uniform response makes an empty allowlist indistinguishable
        from working — nobody would ever see an error, they'd just never get a code.
        Gated on "the operator touched this block at all".
        """
        missing_email = _missing_auth_email_vars(self)
        has_allowlist = bool(self.auth_otp_allowed_email_set or self.auth_otp_allowed_domain_set)
        touched = has_allowlist or len(missing_email) < len(_AUTH_EMAIL_REQUIRED)
        if not touched:
            return self
        # Collected, not short-circuited: report every problem in one boot.
        problems: list[str] = []
        if missing_email:
            problems.append(
                "email OTP sign-in is partially configured — missing "
                + ", ".join(missing_email)
                + " (set them, or clear every AUTH_EMAIL_* / AUTH_OTP_ALLOWED_* "
                "value to turn OTP off)"
            )
        if not has_allowlist:
            problems.append(
                "email OTP sign-in requires a signup allowlist — set "
                "AUTH_OTP_ALLOWED_EMAILS and/or AUTH_OTP_ALLOWED_DOMAINS. "
                "There is no open registration (ADR 0032 decision 5); an empty "
                "allowlist means nobody can ever sign in, and the anti-enumeration "
                "uniform response would hide that from every user who tried"
            )
        if problems:
            raise ValueError("; ".join(problems))
        return self

    @model_validator(mode="after")
    def _validate_openbao_tls(self) -> "Settings":
        """Fail at boot, not on the first secret read, on an OPENBAO_CA_BUNDLE naming no file."""
        bundle = (self.openbao_ca_bundle or "").strip()
        if not bundle:
            return self
        if not Path(bundle).is_file():
            raise ValueError(
                f"OPENBAO_CA_BUNDLE={bundle!r} does not name an existing file. Set it to the "
                "PEM path your vault's certificate chains to, or clear it to use the system "
                "trust store."
            )
        try:
            # Loaded here so a file that is unreadable or not PEM stops the boot, instead of
            # raising from inside the first secret read.
            ssl.create_default_context(cafile=bundle)
        except (ssl.SSLError, OSError) as exc:
            raise ValueError(
                f"OPENBAO_CA_BUNDLE={bundle!r} cannot be used as a CA bundle ({exc}). It must "
                "be a readable PEM file of CA certificates."
            ) from exc
        return self

    @model_validator(mode="after")
    def _validate_email_tls(self) -> "Settings":
        """Fail at boot, not mid-send, on an AUTH_EMAIL_CA_BUNDLE naming no file
        (#1146). Checked even when the OTP block is otherwise untouched.
        """
        bundle = (self.auth_email_ca_bundle or "").strip()
        if bundle and not Path(bundle).is_file():
            raise ValueError(
                f"AUTH_EMAIL_CA_BUNDLE={bundle!r} does not name an existing file. "
                "Set it to the PEM path your OTP mailer's SMTP relay certificate "
                "chains to, or clear it to use the system trust store."
            )
        return self


# Module-level so `auth_email_configured` and the startup validator read the SAME list — "what we
# check" and "what we name in the error" must not drift.
_AUTH_EMAIL_REQUIRED: Final = (
    ("AUTH_EMAIL_SMTP_HOST", "auth_email_smtp_host"),
    ("AUTH_EMAIL_USERNAME", "auth_email_username"),
    ("AUTH_EMAIL_FROM", "auth_email_from"),
    ("AUTH_EMAIL_PASSWORD_SECRET_NAME", "auth_email_password_secret_name"),
)


def _missing_auth_email_vars(settings: "Settings") -> list[str]:
    """Env-var NAMES of the unset/blank OTP mailer fields. `.strip()`, not bare
    truthiness: a whitespace-only host would fail at send time as a DNS error.
    """
    return [
        env_name
        for env_name, field in _AUTH_EMAIL_REQUIRED
        if not str(getattr(settings, field) or "").strip()
    ]


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


def dev_bypass_conflicts(settings: Settings) -> list[str]:
    """Why AUTH_DEV_BYPASS=true must not boot: it is an explicit developer opt-in, never a
    fallback, so it is refused outside ENVIRONMENT=dev and beside any real sign-in mode."""
    if not settings.auth_dev_bypass:
        return []
    problems: list[str] = []
    if settings.environment != "dev":
        problems.append(
            f"AUTH_DEV_BYPASS=true is only honoured with ENVIRONMENT=dev (got "
            f"{settings.environment!r}) — set AUTH_DEV_BYPASS=false on this deployment"
        )
    others = [
        name
        for name, on in (
            ("Azure AD", settings.azure_auth_configured),
            ("generic OIDC", settings.generic_oidc_configured),
            ("email OTP", settings.otp_auth_configured),
        )
        if on
    ]
    if others:
        problems.append(
            "AUTH_DEV_BYPASS=true cannot be combined with a real sign-in mode ("
            + ", ".join(others)
            + ") — pick one; the bypass is never a fallback"
        )
    return problems
