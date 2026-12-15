"""Workspace-admin endpoints — the all-suites / all-users / access overview the
Admin page consumes, plus the SMTP pre-flight test (#737).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import ConfigDict, Field
from sqlalchemy import distinct, func, or_, select
from sqlalchemy.orm import Session

from backend.app.alerting.delivery import reason_text
from backend.app.api.v1._base import ApiModel, ApiRequestModel
from backend.app.core.auth import require_workspace_admin
from backend.app.core.config import Settings, get_settings
from backend.app.core.secrets import SecretStore, get_secret_store
from backend.app.db.models import (
    INCIDENT_ACTIVE_STATUSES,
    Incident,
    Run,
    Suite,
    SuiteNotification,
    SuiteNotificationChannel,
    User,
)
from backend.app.db.session import get_db
from backend.app.lineage.emitter import is_emission_configured
from backend.app.mcp.auth import mcp_enabled
from backend.app.services import admin_service as svc
from backend.app.services import (
    audit_anchor_service,
    audit_read_service,
    audit_scrub,
    audit_service,
    data_subject_requests,
    delivery_service,
    llm_service,
    privacy_settings_service,
    run_dispatch,
    secret_sweep_service,
    telemetry_settings_service,
    workspace_health_service,
)
from backend.app.services.failure_classifier import classify_broker_reason
from backend.app.services.otp_mailer import OtpMailer
from backend.app.worker.celery_app import MONITORED_QUEUE_NAMES

router = APIRouter(
    prefix="/admin",
    tags=["admin"],
    dependencies=[Depends(require_workspace_admin)],
)


class AdminSuiteRead(ApiModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    connection_name: str
    connection_type: str
    env: str
    #: `None` once the creating user is erased (#1319).
    owner_id: UUID | None
    owner_email: str | None
    owner_name: str | None
    check_count: int
    share_count: int
    created_at: datetime
    updated_at: datetime


class AdminUserRead(ApiModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    email: str
    display_name: str | None
    last_seen_at: datetime | None
    created_at: datetime
    owned_suite_count: int
    shared_suite_count: int
    #: The STORED role — what the editor below writes.
    role: str
    #: Whether WORKSPACE_ADMIN_EMAILS grants this user admin regardless of the stored role, so the
    #: UI can explain a `member` row that is nonetheless an admin.
    allowlist_admin: bool


class AdminAccessRead(ApiModel):
    model_config = ConfigDict(from_attributes=True)

    suite_id: UUID
    suite_name: str
    user_id: UUID
    user_email: str
    user_name: str | None
    permission: str
    #: `shares.id` — `None` on an implicit owner row (#1698).
    grant_id: UUID | None


@router.get("/suites", response_model=list[AdminSuiteRead], summary="All suites (admin)")
def all_suites(db: Annotated[Session, Depends(get_db)]) -> list[svc.AdminSuiteRow]:
    return svc.list_all_suites(db)


@router.get("/users", response_model=list[AdminUserRead], summary="All users (admin)")
def all_users(db: Annotated[Session, Depends(get_db)]) -> list[svc.AdminUserRow]:
    return svc.list_all_users(db)


@router.get("/access", response_model=list[AdminAccessRead], summary="Access overview (admin)")
def all_access(db: Annotated[Session, Depends(get_db)]) -> list[svc.AdminAccessRow]:
    return svc.list_all_access(db)


class UserRoleUpdate(ApiRequestModel):
    """`PATCH /admin/users/{id}/role` body (ADR 0033, #742)."""

    #: A Literal, not a bare `str`: an unknown tier is a 422 from the framework rather than
    #: something the service has to reject.
    role: Literal["admin", "member", "viewer"]
    #: Required (true) when an admin demotes THEMSELVES; ignored for anyone else.
    confirm_self: bool = False


@router.patch(
    "/users/{user_id}/role",
    response_model=AdminUserRead,
    summary="Change a user's workspace role (admin)",
)
def set_user_role(
    user_id: UUID,
    payload: UserRoleUpdate,
    current_user: Annotated[User, Depends(require_workspace_admin)],
    db: Annotated[Session, Depends(get_db)],
) -> AdminUserRead:
    """Set `user_id`'s stored workspace role — the one sanctioned way to demote."""
    svc.set_user_role(
        db, user_id, new_role=payload.role, actor=current_user, confirm_self=payload.confirm_self
    )
    # Re-read through the SAME row builder the list uses, so the response carries the identical
    # computed fields (`allowlist_admin`, the suite counts).
    return AdminUserRead.model_validate(svc.get_admin_user(db, user_id))


class AdminWebhookRead(ApiModel):
    model_config = ConfigDict(from_attributes=True)

    provider: str
    auth: str
    inbound_url: str
    token_configured: bool
    signing_secret_name: str | None
    connection_names: list[str]


@router.get(
    "/orchestration/webhooks",
    response_model=list[AdminWebhookRead],
    summary="Inbound orchestration webhook config (admin)",
)
def orchestration_webhooks(
    request: Request,
    db: Annotated[Session, Depends(get_db)],
    secret_store: Annotated[SecretStore, Depends(get_secret_store)],
) -> list[svc.WebhookConfigRow]:
    # The ADF row embeds the shared secret in the URL — admin-gated (router dep)
    # and never logged. Base URL: the configured public host, else the request's.
    base_url = get_settings().public_base_url or str(request.base_url)
    return svc.webhook_configs(db, base_url=base_url, secret_store=secret_store)


# ──────────────────── overview stat cards (#1696) ────────────────────


class OverviewMembersRead(ApiModel):
    """Workspace membership. `pending_first_signin` is `null` — never `0` — while
    DataQ has no invite record to count: a user row is created BY the first
    successful sign-in, so an admitted-but-never-signed-in person leaves no trace
    here. `pending_source` says which it is.
    """

    total: int
    pending_first_signin: int | None = None
    pending_source: Literal["not_available"] = "not_available"


class OverviewSuitesRead(ApiModel):
    """`connections` is the number of DISTINCT connections the suites target, not
    the number of connections configured — a connection no suite runs against is
    not counted.
    """

    total: int
    connections: int


class OverviewIncidentsRead(ApiModel):
    """`open` counts every UNRESOLVED incident, and `acknowledged` is the subset of
    those someone has picked up — so `acknowledged` is never larger than `open`, and
    an acknowledged incident is still open (acknowledging silences nothing).
    """

    open: int
    acknowledged: int


class OverviewRunsTodayRead(ApiModel):
    """Runs created since `since` (the start of the current UTC day, not the
    viewer's local day). `total` also counts queued and cancelled runs, so the three
    named states do not necessarily sum to it.
    """

    total: int
    succeeded: int
    failed: int
    running: int
    since: datetime


class AdminOverviewRead(ApiModel):
    """The four Overview stat cards, workspace-wide (#1696) — counted over every
    suite/run/incident in the workspace, not the caller's grants.
    """

    members: OverviewMembersRead
    suites: OverviewSuitesRead
    incidents: OverviewIncidentsRead
    runs_today: OverviewRunsTodayRead
    generated_at: datetime


@router.get(
    "/overview",
    response_model=AdminOverviewRead,
    summary="Overview stat cards — members, suites, incidents, runs today (admin)",
)
def get_admin_overview(db: Annotated[Session, Depends(get_db)]) -> AdminOverviewRead:
    """Counts only. The health signals beside these cards come from
    `GET /admin/health` and `GET /admin/secret-sweep`, which classify their own
    blind spots; nothing here is inferred from them.
    """
    now = datetime.now(UTC)
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)

    members_total = db.scalar(select(func.count()).select_from(User)) or 0

    suite_total, suite_connections = db.execute(
        select(func.count(Suite.id), func.count(distinct(Suite.connection_id)))
    ).one()

    incidents_open, incidents_acknowledged = db.execute(
        select(
            func.count().filter(Incident.status.in_(INCIDENT_ACTIVE_STATUSES)),
            func.count().filter(Incident.status == "acknowledged"),
        ).select_from(Incident)
    ).one()

    runs_total, runs_succeeded, runs_failed, runs_running = db.execute(
        select(
            func.count(),
            func.count().filter(Run.status == "succeeded"),
            func.count().filter(Run.status == "failed"),
            func.count().filter(Run.status == "running"),
        )
        .select_from(Run)
        .where(Run.created_at >= day_start)
    ).one()

    return AdminOverviewRead(
        members=OverviewMembersRead(total=members_total),
        suites=OverviewSuitesRead(total=suite_total, connections=suite_connections),
        incidents=OverviewIncidentsRead(open=incidents_open, acknowledged=incidents_acknowledged),
        runs_today=OverviewRunsTodayRead(
            total=runs_total,
            succeeded=runs_succeeded,
            failed=runs_failed,
            running=runs_running,
            since=day_start,
        ),
        generated_at=now,
    )


# ──────────────────── workspace health (#1885) ────────────────────


class PollHealthRead(ApiModel):
    """One orchestration connection's poll staleness. `status="unknown"` — never
    healthy — means the connection has never been polled at all (#828).
    `last_polled_at` is the last ATTEMPT (success or failure), not the last
    success — the model tracks no separate success timestamp, so none is
    fabricated here. `status="failing"` means the connection is being polled on
    schedule but every recent attempt has errored; `last_error` then carries the
    classified, secret-free reason.
    """

    connection_id: UUID
    name: str
    provider: str
    last_polled_at: datetime | None
    cadence_seconds: int
    next_expected_at: datetime | None
    status: Literal["on_cadence", "stalled", "failing", "unknown"]
    last_error: str | None


class BeatHealthRead(ApiModel):
    """The beat→broker→worker heartbeat. `status="not_monitored"` means the heartbeat
    task has never recorded a tick — not the same as `alive`.
    """

    last_tick_at: datetime | None
    status: Literal["alive", "stale", "not_monitored"]


class QueueDepthRead(ApiModel):
    name: str
    depth: int


class AdminCredentialHealthRead(ApiModel):
    """One datasource connection's stored-credential health (#1697).

    `status="unknown"` — never `healthy` — means a stored credential has not been used
    since the signal shipped, so nothing has been observed about it.
    `not_applicable` means the connection authenticates with no credential (an
    anonymous bucket, Trino `auth_type: none`), so there is nothing to observe and
    nothing to act on. `failing` means
    the datasource rejected it on its last use, and `last_error` is then the
    classified, secret-free reason. Only credential REJECTIONS move this: a missing
    grant, an unreachable host and a bad table name leave it untouched.

    Derived from real work (runs, dry-runs, profiles, connection tests), not from a
    periodic probe — so a connection nothing uses stays `unknown` indefinitely, which
    is the honest answer rather than a reassuring one. `not_applicable` is derived from
    the connection's auth mode on every read, never stored.
    """

    connection_id: UUID
    name: str
    type: str
    env: str
    status: Literal["healthy", "failing", "unknown", "not_applicable"]
    consecutive_auth_failures: int
    last_auth_failure_at: datetime | None
    last_auth_success_at: datetime | None
    last_error: str | None


class FailedDeliveryRead(ApiModel):
    """A destination whose last alert delivery failed for at least one suite (#2639), with no
    later success. `channel_id` null groups the suites' OWN destinations of `channel_type`
    (their legacy override, or the workspace default they share), named by no channel. The
    suite and failure fields are the most recent failure's; `failed_suite_count` counts every
    suite still failing there. The next repeat of each failure retries it. `reason` is a
    fixed code (`reason_text` its sentence), never error text.
    """

    channel_type: str
    channel_id: UUID | None
    channel_name: str | None
    failed_suite_count: int
    last_failed_at: datetime
    suite_id: UUID
    suite_name: str
    reason: str | None
    reason_text: str | None
    http_status: int | None


class AdminHealthRead(ApiModel):
    """Poll staleness + beat heartbeat + broker queue depth + datasource credential
    health, in one page (#1885/#1697).

    `queues` is `null` — never a fake `0` — when the broker could not be reached;
    `queues_error` then carries the classified, secret-free reason.

    `credentials` lists every DATASOURCE connection (orchestration providers are in
    `polling` instead), worst status first.

    `failed_deliveries` lists only the alert destinations whose last delivery failed, most
    recent first; an empty list means none has failed since it last delivered, not that every
    destination has been tried (a destination no alert has reached yet is not listed).
    """

    polling: list[PollHealthRead]
    beat: BeatHealthRead
    queues: list[QueueDepthRead] | None
    queues_error: str | None
    credentials: list[AdminCredentialHealthRead]
    failed_deliveries: list[FailedDeliveryRead]
    generated_at: datetime


@router.get(
    "/health",
    response_model=AdminHealthRead,
    summary="Workspace health — poll staleness, beat heartbeat, queue depth (admin)",
)
def get_workspace_health(db: Annotated[Session, Depends(get_db)]) -> AdminHealthRead:
    """The signal behind the Overview 'Needs attention' feed and the Integrations
    'Polling health' table (#1696/#1701, epic #1702) — nothing here is derived from a
    per-connection setting DataQ doesn't have: cadence is the fixed workspace-wide
    poll schedule, and every status honestly distinguishes "never observed" from
    "healthy".
    """
    now = datetime.now(UTC)
    settings = get_settings()

    polling = [
        PollHealthRead(
            connection_id=row.connection_id,
            name=row.name,
            provider=row.provider,
            last_polled_at=row.last_polled_at,
            cadence_seconds=row.cadence_seconds,
            next_expected_at=row.next_expected_at,
            status=row.status,
            last_error=row.last_error,
        )
        for row in workspace_health_service.list_poll_health(db, now=now)
    ]

    last_tick = workspace_health_service.read_beat_heartbeat(db)
    beat = BeatHealthRead(
        last_tick_at=last_tick,
        status=workspace_health_service.beat_health_status(
            last_tick, now=now, stale_after_s=settings.beat_watchdog_stale_after_s
        ),
    )

    queue_rows, queues_error = workspace_health_service.broker_queue_depths(
        settings.redis_url, MONITORED_QUEUE_NAMES
    )
    queues = (
        [QueueDepthRead(name=q.name, depth=q.depth) for q in queue_rows]
        if queue_rows is not None
        else None
    )

    credentials = [
        AdminCredentialHealthRead(
            connection_id=row.connection_id,
            name=row.name,
            type=row.type,
            env=row.env,
            status=row.status,
            consecutive_auth_failures=row.consecutive_auth_failures,
            last_auth_failure_at=row.last_auth_failure_at,
            last_auth_success_at=row.last_auth_success_at,
            last_error=row.last_error,
        )
        for row in workspace_health_service.list_credential_health(db)
    ]

    failed_deliveries = [
        FailedDeliveryRead(
            channel_type=row.channel_type,
            channel_id=row.channel_id,
            channel_name=row.channel_name,
            failed_suite_count=row.failed_suite_count,
            last_failed_at=row.last_failed_at,
            suite_id=row.suite_id,
            suite_name=row.suite_name,
            reason=row.reason,
            reason_text=reason_text(row.reason),
            http_status=row.http_status,
        )
        for row in delivery_service.list_failed_destinations(db)
    ]

    return AdminHealthRead(
        polling=polling,
        beat=beat,
        queues=queues,
        queues_error=queues_error,
        credentials=credentials,
        failed_deliveries=failed_deliveries,
        generated_at=now,
    )


# ──────────────────── orphan-secret sweep report (#1886) ────────────────────


class SecretSweepReportRead(ApiModel):
    """The last orphan-secret sweep run, beat OR manual. `status="never_run"` means
    the sweep has never recorded a report — never read that as `orphan_count=0`;
    `status="skipped"` means a run happened but never actually enumerated the store
    (grace disabled, or the store cannot list its own secrets) — also never `0`.
    `orphan_count` is `None` (never `0`) on either a skip or a store outage; `error`
    then carries the classified, secret-free reason. `scanned`/`unknown_age_count`/
    `too_young_count` are the store-side total and the two other unowned buckets a
    completed run split secrets into — also `None` on a skip/outage, so N secrets the
    store couldn't date (often an OpenBao token missing metadata `read`) doesn't read
    as a clean vault. `orphan_names` are secret NAMES only, capped at 200 — see
    `truncated`.
    """

    status: Literal["never_run", "recorded", "skipped"]
    ran_at: datetime | None = None
    mode: Literal["report", "purge"] | None = None
    orphan_count: int | None = None
    orphan_names: list[str] = Field(default_factory=list)
    truncated: bool = False
    scanned: int | None = None
    unknown_age_count: int | None = None
    too_young_count: int | None = None
    store: str | None = None
    error: str | None = None


@router.get(
    "/secret-sweep",
    response_model=SecretSweepReportRead,
    summary="Last orphan-secret sweep report (admin)",
)
def get_secret_sweep_report(db: Annotated[Session, Depends(get_db)]) -> SecretSweepReportRead:
    report = secret_sweep_service.read_sweep_report(db)
    if report is None:
        return SecretSweepReportRead(status="never_run")
    return SecretSweepReportRead(
        status=report.status,
        ran_at=report.ran_at,
        mode=report.mode,
        orphan_count=report.orphan_count,
        orphan_names=report.orphan_names,
        truncated=report.truncated,
        scanned=report.scanned,
        unknown_age_count=report.unknown_age_count,
        too_young_count=report.too_young_count,
        store=report.store,
        error=report.error,
    )


class SecretSweepRunResponse(ApiModel):
    status: str = "queued"
    task_id: str


@router.post(
    "/secret-sweep/run",
    response_model=SecretSweepRunResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Run the orphan-secret sweep now — report-only (admin)",
)
def run_secret_sweep(
    current_user: Annotated[User, Depends(require_workspace_admin)],
    db: Annotated[Session, Depends(get_db)],
) -> SecretSweepRunResponse:
    """Enqueues the existing beat task in report-only mode, REGARDLESS of
    `SECRET_ORPHAN_PURGE` — a UI-triggered run must never purge a live warehouse
    credential. Returns immediately with the Celery task id; the result lands in
    `GET /admin/secret-sweep` once the worker picks it up.
    503 with a classified broker reason when the broker is down; nothing enqueued, no audit row.
    """
    try:
        task_id = run_dispatch.dispatch_secret_sweep()
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=classify_broker_reason(exc),
        ) from exc
    audit_service.record(
        db,
        action="secret_sweep.run",
        entity_type="secret_sweep",
        entity_id=None,
        actor=current_user,
        after={"task_id": task_id, "mode": "report"},
    )
    db.commit()
    return SecretSweepRunResponse(task_id=task_id)


class AuthEmailTestResponse(ApiModel):
    status: str = "ok"
    to: str


@router.post(
    "/auth-email/test",
    response_model=AuthEmailTestResponse,
    summary="SMTP pre-flight test — send a test email to the caller (ADR 0032, #737)",
)
def test_auth_email(
    current_user: Annotated[User, Depends(require_workspace_admin)],
    secret_store: Annotated[SecretStore, Depends(get_secret_store)],
) -> AuthEmailTestResponse:
    """Send a real test message to the CALLER's own address over the configured
    `AUTH_EMAIL_*` transport, so a misconfigured mailer is caught at install time
    rather than at a teammate's first sign-in attempt (issue #737).

    No recipient input, so it cannot relay mail. Failures: 503 (mailer not
    configured / secret store unreachable) or 502 with machine-readable
    `detail.stage` in connect/tls/auth/send. Throttled per admin (#1147,
    `ADMIN_EMAIL_PREFLIGHT_PER_10MIN`): over the cap is a real 429, and the
    charge lands BEFORE the send — a failed attempt still spends a slot.
    """
    # Before the mailer is even constructed — the point is not to reach the relay.
    svc.enforce_preflight_quota(current_user.id)
    mailer = OtpMailer(secret_store)
    mailer.send_preflight(to=current_user.email)
    return AuthEmailTestResponse(to=current_user.email)


# ──────────────────── outbound-LLM provider config (ADR 0042, #1511) ────────────────────


class LlmSettingsRead(ApiModel):
    configured: bool
    provider: str | None = None
    base_url: str | None = None
    model: str | None = None
    structured_output: str | None = None
    enabled: bool = False
    #: Whether a credential REFERENCE is stored — the value itself is never
    #: returned, and this is NOT confirmation the secret still resolves (#1849):
    #: the store can be purged or recreated out from under a saved config. Use
    #: `POST /admin/llm/test` for a live resolvability check — it reports
    #: `llm_credential_missing` distinctly when the reference is dangling.
    has_credential: bool = False
    #: `snowflake_cortex`: the Snowflake connection the model runs under (null once deleted).
    connection_id: UUID | None = None
    updated_at: datetime | None = None


class LlmSettingsUpdate(ApiRequestModel):
    provider: Literal["anthropic", "openai_compatible", "snowflake_cortex"]
    model: str
    base_url: str | None = None
    #: Write-only; omit to keep the stored credential (refused if the destination moved).
    api_key: str | None = None
    structured_output: Literal["native", "prompt_json"] = "native"
    enabled: bool = True
    #: Required for `snowflake_cortex` (a Snowflake connection), refused otherwise.
    connection_id: UUID | None = None


class LlmTestResponse(ApiModel):
    ok: bool
    model: str | None = None
    latency_ms: int | None = None
    reply_chars: int | None = None
    error_code: str | None = None
    error: str | None = None


def _llm_settings_read(row: Any) -> LlmSettingsRead:
    if row is None:
        return LlmSettingsRead(configured=False)
    return LlmSettingsRead(
        configured=True,
        provider=row.provider,
        base_url=row.base_url,
        model=row.model,
        structured_output=row.structured_output,
        enabled=row.enabled,
        has_credential=(
            row.connection_id is not None
            if row.provider == llm_service.CORTEX_PROVIDER
            else row.api_key_secret_ref is not None
        ),
        connection_id=row.connection_id,
        updated_at=row.updated_at,
    )


@router.get("/llm", response_model=LlmSettingsRead, summary="Outbound-LLM provider config (admin)")
def get_llm_settings(db: Annotated[Session, Depends(get_db)]) -> LlmSettingsRead:
    return _llm_settings_read(llm_service.get_settings_row(db))


@router.put(
    "/llm", response_model=LlmSettingsRead, summary="Save the outbound-LLM provider (admin)"
)
def put_llm_settings(
    payload: LlmSettingsUpdate,
    current_user: Annotated[User, Depends(require_workspace_admin)],
    db: Annotated[Session, Depends(get_db)],
    secret_store: Annotated[SecretStore, Depends(get_secret_store)],
) -> LlmSettingsRead:
    """An enabled config is live-tested first (the `POST /admin/llm/test` probe) and refused with
    422 `llm_test_failed_on_save` if it fails (#1927); a disabled one is saved untested.
    """
    row = llm_service.save_tested_settings(
        db,
        draft=llm_service.LlmSettingsDraft(
            provider=payload.provider,
            model=payload.model,
            base_url=payload.base_url,
            api_key=payload.api_key,
            structured_output=payload.structured_output,
            enabled=payload.enabled,
            connection_id=payload.connection_id,
        ),
        actor=current_user,
        secret_store=secret_store,
    )
    db.commit()
    return _llm_settings_read(row)


@router.post(
    "/llm/test",
    response_model=LlmTestResponse,
    summary="Live-probe an LLM config draft — draft isn't saved, the call is audited (admin)",
)
def test_llm_settings(
    payload: LlmSettingsUpdate,
    current_user: Annotated[User, Depends(require_workspace_admin)],
    db: Annotated[Session, Depends(get_db)],
    secret_store: Annotated[SecretStore, Depends(get_secret_store)],
) -> LlmTestResponse:
    return LlmTestResponse(
        **llm_service.test_settings(
            db,
            draft=llm_service.LlmSettingsDraft(
                provider=payload.provider,
                model=payload.model,
                base_url=payload.base_url,
                api_key=payload.api_key,
                structured_output=payload.structured_output,
                enabled=payload.enabled,
                connection_id=payload.connection_id,
            ),
            secret_store=secret_store,
            actor=current_user,
        )
    )


# ───────────────────────── audit log (ADR 0041, #1318) ─────────────────────────


class AuditEventRead(ApiModel):
    """One audit event."""

    id: str
    occurred_at: str
    action_class: str
    action: str
    entity_type: str
    entity_id: str | None
    actor_user_id: str | None
    actor_kind: str
    actor_label: str | None
    actor_display: str | None
    before: dict[str, Any] | None
    after: dict[str, Any] | None
    request_id: str | None
    scrubbed_at: datetime | None = Field(
        default=None,
        description="Set when a check event's `config` was scrubbed: it then keeps only the "
        "tested `column`. The `audit_event.scrub` event naming this one says who, when and why.",
    )
    scrubbable: bool = Field(
        default=False,
        description="Whether a scrub of this event would remove anything: a check event whose "
        "`config` still holds more than its tested `column`.",
    )


class AuditEventPage(ApiModel):
    """A page of events plus the fields needed to interpret it honestly."""

    events: list[AuditEventRead]
    total: int
    truncated: bool
    #: The configured retention window and the point before which events have been swept (`null`
    #: when the sweep is disabled).
    retention_days: int
    retained_since: datetime | None


def _assume_utc(value: datetime | None) -> datetime | None:
    """Interpret a naive datetime as UTC. See the note in `list_audit_events`."""
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


@router.get(
    "/audit-events",
    response_model=AuditEventPage,
    summary="Query the append-only audit log (workspace-admin only)",
)
def list_audit_events(
    db: Annotated[Session, Depends(get_db)],
    action_class: Literal["config", "access"] | None = None,
    entity_type: str | None = None,
    entity_id: UUID | None = None,
    actor_user_id: UUID | None = None,
    action: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    limit: int = 50,
    offset: int = 0,
) -> AuditEventPage:
    """The durable record of deliberate acts by a principal, newest first."""
    # A naive datetime compared against a `timestamptz` column is interpreted in the database
    # session's `TimeZone`.
    since = _assume_utc(since)
    until = _assume_utc(until)

    page = audit_read_service.list_events(
        db,
        action_class=action_class,
        entity_type=entity_type,
        entity_id=entity_id,
        actor_user_id=actor_user_id,
        action=action,
        since=since,
        until=until,
        limit=limit,
        offset=offset,
    )
    return AuditEventPage(
        events=[AuditEventRead(**audit_read_service.as_dict(e)) for e in page.events],
        total=page.total,
        truncated=page.truncated,
        retention_days=page.retention_days,
        retained_since=page.retained_since,
    )


class AuditChainStatus(ApiModel):
    """The verification tooling ADR 0041 §9 / #1460 requires — not just a
    boolean, so an admin can see WHAT is or isn't covered.
    """

    #: "ok" (every hashed row verified) | "broken" (a mismatch was found, a hashed row is not
    #: in the chain, or an unhashed row is dated after the chain started) | "empty" (no hashed
    #: rows exist yet — nothing to verify, not the same as "ok").
    status: Literal["ok", "broken", "empty"]
    verified_count: int
    #: Unhashed rows dated before the chain started — real audit history, just not covered
    #: by it. Reported, never silently folded into `verified_count`.
    unverifiable_legacy_count: int
    chain_head_hash: str | None
    #: Rows vouched for by a verified scrub event rather than their own hash, because a payload
    #: path was scrubbed. Included in `verified_count`.
    scrubbed_count: int = 0
    #: Whether TAMPER_ANCHOR is configured. "ok" with anchor_mode="none" means the
    #: chain is internally consistent but NOT independently verifiable by anyone
    #: who could also rewrite the whole table — see ADR 0041 §9.
    anchor_mode: Literal["none", "webhook", "object_lock"]
    #: Null with status "broken" when every link holds but `unreached_count` or
    #: `late_unhashed_count` is not zero.
    first_break: dict[str, Any] | None
    #: Hashed events that no link from the chain head leads to: either they were inserted beside
    #: the chain, or the recorded head was altered and they are the genuine ones. Null after a
    #: break, where the walk stopped.
    unreached_count: int | None = None
    #: Up to 20 of them, newest first.
    unreached_event_ids: list[UUID] = Field(default_factory=list)
    #: Unhashed events dated more than a day after the chain started. DataQ hashes every event
    #: it writes, so they were inserted directly. An event backdated to before the chain's start
    #: is counted in `unverifiable_legacy_count` instead.
    late_unhashed_count: int = 0
    #: Up to 20 of them, newest first.
    late_unhashed_event_ids: list[UUID] = Field(default_factory=list)
    #: The published heads read back from the anchor and matched against the local
    #: chain (#2310) — only an anchor DataQ can read (object_lock) fills this; null
    #: for none/webhook. "unavailable" is a store outage, never folded into "empty".
    anchors: AnchorVerificationRead | None = None


class AnchorFinding(ApiModel):
    key: str
    label: str | None
    head_hash: str | None
    as_of: datetime | None
    match: Literal["present", "purged", "missing", "malformed"]


class AnchorVerificationRead(ApiModel):
    #: "ok" (every anchor's head is in the chain or explained by a purge) |
    #: "mismatch" (a published head is missing — a restore to before it, or a
    #: rewritten chain — or an object under the prefix is not an anchor) |
    #: "empty" (nothing published yet) | "unavailable" (the store could not be read).
    status: Literal["ok", "mismatch", "empty", "unavailable"]
    checked_count: int
    present_count: int
    purged_count: int
    missing_count: int
    malformed_count: int
    findings: list[AnchorFinding]
    truncated: bool
    error: str | None
    #: Scrub receipts read back. A scrub event with no receipt makes the status "mismatch": the
    #: app did not write it, or its publish failed. Scrubs from before the anchor's first publish
    #: are not judged.
    scrub_receipt_count: int = 0
    unanchored_scrub_count: int = 0
    unanchored_scrub_event_ids: list[str] = Field(default_factory=list)
    #: Receipts naming no scrub event that retention explains, or foreign objects under the
    #: receipt prefix.
    orphan_receipt_count: int = 0


class AuditEventScrubRequest(ApiRequestModel):
    reason: str = Field(min_length=1, max_length=500)


@router.post(
    "/audit-events/{event_id}/scrub",
    response_model=AuditEventRead,
    summary="Scrub a check audit event's config (workspace-admin only)",
)
def scrub_audit_event(
    event_id: UUID,
    payload: AuditEventScrubRequest,
    db: Annotated[Session, Depends(get_db)],
    current_user: Annotated[User, Depends(require_workspace_admin)],
) -> AuditEventRead:
    """The one exception to append-only (ADR 0041 §9): replace a check event's `config` with
    its tested `column`, for a value that should never have been stored. The row keeps its hash,
    so the chain and anchored heads still verify; an `audit_event.scrub` event records who, why
    and the hashes, never the value. 409 when the event holds nothing to scrub or no longer
    matches its hash.
    """
    target = audit_scrub.scrub_event(db, event_id, actor=current_user, reason=payload.reason)
    db.commit()
    db.refresh(target)
    return AuditEventRead(**audit_read_service.as_dict(target))


@router.get(
    "/audit-events/verify",
    response_model=AuditChainStatus,
    summary="Verify the audit hash chain for tampering (workspace-admin only)",
)
def verify_audit_chain(db: Annotated[Session, Depends(get_db)]) -> AuditChainStatus:
    """The verification tooling for the tamper-evidence hash chain (#1460)."""
    result, anchors = audit_anchor_service.verify_chain_and_anchors(db)
    if not result.ok:
        status: Literal["ok", "broken", "empty"] = "broken"
    elif result.verified_count == 0:
        status = "empty"
    else:
        status = "ok"
    break_info = (
        None
        if result.first_break is None
        else {
            "event_id": str(result.first_break.event_id),
            "occurred_at": (
                result.first_break.occurred_at.isoformat()
                if result.first_break.occurred_at is not None
                else None
            ),
            "expected_prev_hash": result.first_break.expected_prev_hash,
            "actual_prev_hash": result.first_break.actual_prev_hash,
        }
    )
    settings = get_settings()
    return AuditChainStatus(
        status=status,
        verified_count=result.verified_count,
        unverifiable_legacy_count=result.unverifiable_legacy_count,
        chain_head_hash=result.chain_head_hash,
        scrubbed_count=result.scrubbed_count,
        anchor_mode=settings.tamper_anchor,
        first_break=break_info,
        unreached_count=result.unreached_count,
        unreached_event_ids=list(result.unreached_event_ids),
        late_unhashed_count=result.late_unhashed_count,
        late_unhashed_event_ids=list(result.late_unhashed_event_ids),
        anchors=(
            None
            if anchors is None
            else AnchorVerificationRead(
                status=anchors.status,
                checked_count=anchors.checked_count,
                present_count=anchors.present_count,
                purged_count=anchors.purged_count,
                missing_count=anchors.missing_count,
                malformed_count=anchors.malformed_count,
                findings=[
                    AnchorFinding(
                        key=f.key,
                        label=f.label,
                        head_hash=f.head_hash,
                        as_of=f.as_of,
                        match=f.match,
                    )
                    for f in anchors.findings
                ],
                truncated=anchors.truncated,
                error=anchors.error,
                scrub_receipt_count=anchors.scrub_receipt_count,
                unanchored_scrub_count=anchors.unanchored_scrub_count,
                unanchored_scrub_event_ids=anchors.unanchored_scrub_event_ids,
                orphan_receipt_count=anchors.orphan_receipt_count,
            )
        ),
    )


# ──────────────── workspace configuration readout (#1516) ───────────────────


class RetentionSettingRead(ApiModel):
    """One retention clock, as the deployment configured it."""

    #: The environment variable that sets it.
    variable: str
    value: int
    unit: Literal["days", "hours"]
    #: What the sweep removes once the clock runs out.
    detail: str


class SignupAllowlistRead(ApiModel):
    """One deployment allowlist, as configured — identifiers only, never a secret."""

    variable: str
    kind: Literal["emails", "domains"]
    values: list[str]
    #: Whether this deployment signs people in through the mode that reads this list. False
    #: means the mode is not in use, so the values are shown but inert. True with an empty
    #: list on an OIDC deployment is the open posture `idp_decides_signup` names.
    active: bool
    #: `sign_in` admits the address; `sign_in_and_admin_role` admits it AND grants Admin
    #: regardless of the stored role (`WORKSPACE_ADMIN_EMAILS` does both — ADR 0033 decision 6).
    grants: Literal["sign_in", "sign_in_and_admin_role"]


class WorkspaceConfigRead(ApiModel):
    """Deployment-set values an admin can read in the app but only change by
    editing the deployment's configuration and restarting.
    """

    retention: list[RetentionSettingRead]
    signup_allowlists: list[SignupAllowlistRead]
    #: Role a user provisioned at first sign-in lands on, per mode (ADR 0033 decision 8).
    oidc_default_role: Literal["member", "viewer"]
    otp_default_role: Literal["member", "viewer"]
    #: The authenticator this deployment signs people in with (ADR 0032 ladder).
    sign_in_mode: Literal["azure_ad", "oidc", "otp", "dev_bypass", "none"]
    #: True when the identity provider alone decides who may sign in: Azure AD (the tenant is
    #: the gate, there is no app-side allowlist) or generic OIDC with no `OIDC_ALLOWED_*` set
    #: (the open-pool posture #1386 fixed). An admin must see this, not infer it from empty rows.
    idp_decides_signup: bool
    #: True on a local stack signing in through the developer bypass: no allowlist gates it.
    dev_bypass_active: bool


def _sign_in_mode(s: Settings) -> Literal["azure_ad", "oidc", "otp", "dev_bypass", "none"]:
    if s.azure_auth_configured:
        return "azure_ad"
    if s.generic_oidc_configured:
        return "oidc"
    if s.otp_auth_configured:
        return "otp"
    if s.dev_bypass_active:
        return "dev_bypass"
    return "none"


@router.get(
    "/workspace-config",
    response_model=WorkspaceConfigRead,
    summary="Retention clocks and sign-in allowlists as deployed (workspace-admin only)",
)
def get_workspace_config() -> WorkspaceConfigRead:
    """Read-only: these values come from the environment, not the database."""
    settings = get_settings()
    active_vars: set[str] = set()
    if settings.generic_oidc_configured:
        active_vars |= {"OIDC_ALLOWED_EMAILS", "OIDC_ALLOWED_DOMAINS"}
    if settings.otp_auth_configured:
        active_vars |= {"AUTH_OTP_ALLOWED_EMAILS", "AUTH_OTP_ALLOWED_DOMAINS"}

    def _allowlist(
        variable: str, kind: Literal["emails", "domains"], values: frozenset[str]
    ) -> SignupAllowlistRead:
        return SignupAllowlistRead(
            variable=variable,
            kind=kind,
            values=sorted(values),
            active=variable in active_vars,
            grants="sign_in",
        )

    return WorkspaceConfigRead(
        retention=[
            RetentionSettingRead(
                variable="SAMPLE_FAILURES_RETENTION_DAYS",
                value=settings.sample_failures_retention_days,
                unit="days",
                detail=(
                    "Failing-row samples and captured cell values are removed from stored "
                    "results; the result row and its metric value stay."
                ),
            ),
            RetentionSettingRead(
                variable="AUDIT_RETENTION_DAYS",
                value=settings.audit_retention_days,
                unit="days",
                detail="Audit events older than this are deleted by the daily sweep.",
            ),
            RetentionSettingRead(
                variable="OTP_CODES_RETENTION_HOURS",
                value=settings.otp_codes_retention_hours,
                unit="hours",
                detail="Spent and expired sign-in codes are deleted.",
            ),
            RetentionSettingRead(
                variable="NOTIFICATIONS_RETENTION_DAYS",
                value=settings.notifications_retention_days,
                unit="days",
                detail=(
                    "In-app notification feed entries older than this are deleted, read or "
                    "not; the runs and incidents they pointed at stay."
                ),
            ),
            RetentionSettingRead(
                variable="ASSET_ORPHAN_RETENTION_DAYS",
                value=settings.asset_orphan_retention_days,
                unit="days",
                detail=(
                    "Asset rows no suite, run or lineage edge references any more are deleted "
                    "once they have been unreferenced this long."
                ),
            ),
        ],
        signup_allowlists=[
            _allowlist("OIDC_ALLOWED_EMAILS", "emails", settings.oidc_allowed_email_set),
            _allowlist("OIDC_ALLOWED_DOMAINS", "domains", settings.oidc_allowed_domain_set),
            _allowlist("AUTH_OTP_ALLOWED_EMAILS", "emails", settings.auth_otp_allowed_email_set),
            _allowlist("AUTH_OTP_ALLOWED_DOMAINS", "domains", settings.auth_otp_allowed_domain_set),
            SignupAllowlistRead(
                variable="WORKSPACE_ADMIN_EMAILS",
                kind="emails",
                values=sorted(settings.workspace_admin_email_set),
                active=True,
                grants="sign_in_and_admin_role",
            ),
        ],
        oidc_default_role=settings.auth_oidc_default_role,
        otp_default_role=settings.auth_otp_default_role,
        sign_in_mode=_sign_in_mode(settings),
        idp_decides_signup=settings.azure_auth_configured
        or (settings.generic_oidc_configured and not settings.oidc_allowlist_configured),
        dev_bypass_active=settings.dev_bypass_active,
    )


# ───────────────────── deployment posture (G4 / #434) ──────────────────────


class ExternalTransfer(ApiModel):
    """One way data can leave the declared jurisdiction."""

    name: str
    enabled: bool
    detail: str


class DeploymentPostureRead(ApiModel):
    """What an auditor needs to answer "where does our data live, and what can
    take it elsewhere?" without shell access to the deployment.
    """

    #: The jurisdiction this deployment declares (`DEPLOYMENT_REGION`).
    region: str | None
    #: Zero-sample privacy mode (#1676): when True, no failing-row sample is ever
    #: persisted anywhere in this deployment — aggregates/metric_value/unexpected-counts
    #: only, across results, alerts and MCP. This is the EFFECTIVE value (#1887):
    #: the environment floor OR the workspace setting.
    zero_sample_mode: bool
    #: Which of the two turned it on — `env` (pinned by PRIVACY_ZERO_SAMPLE_MODE and
    #: not switchable in the app), `db` (the admin toggle) or `off`. An auditor
    #: reading `zero_sample_mode` alone cannot tell a pinned deployment from one
    #: an admin can flip back at any moment.
    zero_sample_source: Literal["env", "db", "off"]
    #: Ways data can leave that jurisdiction, each with whether it is live here.
    external_transfers: list[ExternalTransfer]


def _zero_sample_detail(*, zero_sample: bool, on: str, off: str) -> str:
    """Shared on/off phrasing for a transfer vector zero-sample mode (#1676)
    changes, following `_llm_intelligence_transfer`'s per-state-detail precedent
    rather than a hand-duplicated ternary at each call site.
    """
    return on if zero_sample else off


def _usage_telemetry_transfer(db: Session, settings: Settings) -> ExternalTransfer:
    """The product-usage telemetry row (ADR 0050): disclosed in BOTH states, naming the sink."""
    enabled = telemetry_settings_service.effective(db)
    sink = settings.telemetry_sink
    if enabled:
        destination = (
            f"a JSON-lines file on the deployment's own disk ({settings.telemetry_file_path})"
            if sink == "file"
            else "the configured OpenTelemetry exporter(s) — the same OTLP endpoint and/or "
            "App Insights resource the traces and logs go to"
        )
        detail = (
            "Usage telemetry is ON (admin opt-in + TELEMETRY_SINK): event names, counts, "
            "durations and closed-vocabulary attributes (check kind, datasource type, page "
            f"route name, outcome) go to {destination}. Never a table or column name, SQL, "
            "suite or check name, email or credential: every attribute value is validated "
            "against the published vocabulary before it is recorded."
        )
    else:
        if not telemetry_settings_service.stored_enabled(db):
            why = "the admin has not opted in"
        elif not telemetry_settings_service.sink_active():
            why = "TELEMETRY_SINK is off, so the admin's opt-in sends nothing"
        else:
            why = (
                f"TELEMETRY_SINK={sink} is set but the sink could not be started — the api "
                "log says why — so the admin's opt-in sends nothing"
            )
        detail = (
            f"Usage telemetry is OFF ({why}). Nothing about how this workspace is used "
            "leaves the deployment, and DataQ's authors receive nothing in any state."
        )
    return ExternalTransfer(name="usage_telemetry", enabled=enabled, detail=detail)


def _llm_intelligence_transfer(db: Session) -> ExternalTransfer:
    """The outbound-LLM posture row (ADR 0042): honest in BOTH states."""
    row = llm_service.get_settings_row(db)
    if row is not None and row.enabled:
        destination = (
            f"Configured to Snowflake Cortex (model {row.model}), by an admin: the model "
            "runs inside the Snowflake account of a configured connection, under that "
            "connection's own credential — no third party, though an account that enables "
            "Cortex cross-region inference may process the prompt in another region. "
            if row.provider == llm_service.CORTEX_PROVIDER
            else f"Configured to a {row.provider} endpoint (model {row.model}), by an "
            "admin, with the customer's own credential (ADR 0042). "
        )
        return ExternalTransfer(
            name="llm_intelligence",
            enabled=True,
            detail=(
                "The OUTBOUND direction — DataQ calling a model on its own behalf. "
                + destination
                + "SQL-generation prompts send the schema and each column's null and "
                "distinct counts. Check-suggestion prompts also send each profiled "
                "column's minimum, maximum and five most frequent values with their "
                "counts — real data values — except on a column classified as "
                "sensitive (the column policy, warehouse tags or fail-closed mode), "
                "where they are masked. Root-cause-analysis narratives additionally "
                "send the triggering check's own observed_value — routed through "
                "the same G3 column-policy/tag floor (#1772) — and expected_value "
                "(the check's configuration, held to the same floor: on a sensitive "
                "column the values it holds are withheld, as everywhere else). "
                "Never raw sample rows. Every call — "
                "feature invocation or admin test probe alike — is recorded in "
                "llm_invocations with requester and token counts, kept for the "
                "audit retention window; what the model returned is cleared after "
                "LLM_CONTENT_RETENTION_DAYS (a narrative waits while its incident is "
                "active). Distinct from mcp_ai_clients above, which is inbound."
            ),
        )
    if row is not None:
        return ExternalTransfer(
            name="llm_intelligence",
            enabled=False,
            detail=(
                f"The OUTBOUND direction — DataQ calling a model on its own behalf — "
                f"is CONFIGURED (a {row.provider} endpoint"
                + (
                    ""
                    if row.provider == llm_service.CORTEX_PROVIDER
                    else " with a stored credential"
                )
                + ") but disabled, so the feature endpoints refuse. The admin "
                "test probe can still transmit a fixed test prompt to that "
                "endpoint — recorded in llm_invocations like any other call. "
                "Re-enabling is one admin toggle; delete the config to "
                "remove the stored credential. Distinct from mcp_ai_clients "
                "above, which is inbound."
            ),
        )
    return ExternalTransfer(
        name="llm_intelligence",
        enabled=False,
        detail=(
            "The OUTBOUND direction — DataQ calling a model on its own behalf — "
            "is built (ADR 0042) but not configured: no provider, no stored "
            "credential, nothing leaves on the feature endpoints' behalf. The "
            "admin test probe is independent of this row, though — it can still "
            "send a hand-entered draft's fixed test prompt to a real endpoint "
            "before anything is ever saved, recorded like any other call. When "
            "enabled it is a Ch. V transfer by "
            "construction (schema plus masked profiler statistics for SQL "
            "generation and check suggestions; RCA narratives also send the "
            "triggering check's own observed_value, masked through the same "
            "G3 floor, and expected_value, the check's configuration, with a "
            "sensitive column's values withheld; never raw sample rows; "
            "local-endpoint option). Listed while absent "
            "on purpose: an auditor should see it "
            "was considered, not infer its absence. Distinct from "
            "mcp_ai_clients above, which is inbound."
        ),
    )


def _display_url(url: str) -> str:
    """Scheme, host and path only: a signed ingest URL can carry a credential in its
    userinfo or query, and this response is meant to be shown to auditors."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    if parts.port:
        host = f"{host}:{parts.port}"
    return urlunsplit((parts.scheme, host, parts.path, "", ""))


def _tamper_anchor_transfer(settings: Any) -> ExternalTransfer:
    """The audit-chain anchor (ADR 0041 §9) as a transfer vector (#2397): the
    head hash, a label, an event count and a timestamp leave the database — never
    an audit row's content."""
    payload = (
        "What leaves is the chain head: a SHA-256 hash, a label, the hashed-event "
        "count and a timestamp — never an audit event's actor, action or payload."
    )
    if settings.tamper_anchor == "webhook":
        destination = _display_url(settings.tamper_anchor_webhook_url)
        return ExternalTransfer(
            name="tamper_anchor",
            enabled=True,
            detail=(
                f"The audit hash-chain head is HMAC-signed and POSTed daily, and before "
                f"every retention purge, to {destination} — an "
                "operator-chosen endpoint DataQ never reads back. " + payload
            ),
        )
    if settings.tamper_anchor == "object_lock":
        provider = settings.tamper_anchor_object_lock_provider
        where = (
            f"Azure container '{settings.tamper_anchor_object_lock_bucket}' at "
            f"{settings.tamper_anchor_object_lock_account_url} (immutability policy)"
            if provider == "azure"
            else (
                f"S3 bucket '{settings.tamper_anchor_object_lock_bucket}' "
                + (
                    f"at {settings.tamper_anchor_object_lock_endpoint_url}"
                    if settings.tamper_anchor_object_lock_endpoint_url
                    else f"in region {settings.tamper_anchor_object_lock_region}"
                )
                + f" (Object Lock {settings.tamper_anchor_object_lock_mode})"
            )
        )
        return ExternalTransfer(
            name="tamper_anchor",
            enabled=True,
            detail=(
                f"The audit hash-chain head is written daily, and before every retention "
                f"purge, as an immutable object under "
                f"'{settings.tamper_anchor_object_lock_prefix}/' in {where}, retained "
                f"{settings.tamper_anchor_object_lock_retention_days} days. DataQ reads it "
                "back only to verify the chain. " + payload
            ),
        )
    return ExternalTransfer(
        name="tamper_anchor",
        enabled=False,
        detail=(
            "No external anchor is configured (TAMPER_ANCHOR=none): the audit hash chain "
            "is computed but never leaves the database, so it is only internally "
            "consistent — an actor who can rewrite the whole table can rewrite the "
            "hashes with it. When enabled (webhook or object_lock), "
            + payload[0].lower()
            + payload[1:]
        ),
    )


_OPENLINEAGE_CONTENT = (
    "dataset, job, check and column names, statuses, the checks' numeric limits, and what each "
    "check measured as a count, percentage, age or score. Never a failing-row sample, a column's "
    "value or an aggregate of one, or custom SQL."
)


def _openlineage_transfer() -> ExternalTransfer:
    """OpenLineage emission (ADR 0034) as a transfer vector (#2397)."""
    configured = is_emission_configured()
    return ExternalTransfer(
        name="openlineage_emission",
        enabled=configured,
        detail=(
            (
                "Every suite run emits a START and a terminal OpenLineage RunEvent to the "
                "configured OpenLineage endpoint (OPENLINEAGE_URL or the library's own "
                f"transport env), with DQ facets: {_OPENLINEAGE_CONTENT} "
                "The catalog behind that endpoint is operator-chosen."
            )
            if configured
            else (
                "OpenLineage emission is not configured: no run event leaves this "
                "deployment. When enabled (OPENLINEAGE_URL, or the library's transport "
                "env, with OPENLINEAGE_DISABLED unset) every suite run emits a START and "
                f"a terminal RunEvent to an operator-chosen catalog: {_OPENLINEAGE_CONTENT} "
                "Listed while absent so an auditor sees it was considered."
            )
        ),
    )


@router.get(
    "/deployment",
    response_model=DeploymentPostureRead,
    summary="Declared data residency and external-transfer vectors (workspace-admin only)",
)
def get_deployment_posture(db: Annotated[Session, Depends(get_db)]) -> DeploymentPostureRead:
    """The declared residency posture (GDPR Ch. V, G4/#434)."""
    settings = get_settings()
    # Per-suite notification configs count too.
    per_suite_alerting = bool(
        db.scalar(
            select(func.count())
            .select_from(SuiteNotification)
            .where(
                SuiteNotification.enabled.is_(True),
                or_(
                    SuiteNotification.webhook_secret_ref.isnot(None),
                    SuiteNotification.slack_webhook_secret_ref.isnot(None),
                    SuiteNotification.email_recipients.isnot(None),
                ),
            )
        )
    )
    # A linked channel delivers whether or not the suite has an inline value of its own.
    channel_alerting = bool(db.scalar(select(func.count()).select_from(SuiteNotificationChannel)))
    zero_sample = privacy_settings_service.zero_sample_mode(db)
    transfers = [
        ExternalTransfer(
            name="alert_delivery",
            enabled=bool(
                settings.teams_webhook_secret_name
                or settings.slack_webhook_secret_name
                or settings.email_to
            )
            or per_suite_alerting
            or channel_alerting,
            detail=_zero_sample_detail(
                zero_sample=zero_sample,
                on=(
                    "Zero-sample privacy mode is ON: alerts carry check names, statuses "
                    "and aggregate counts only — no failing-row sample is ever included, "
                    "not even redacted."
                ),
                off=(
                    "Alerts carry check names, statuses and — when a failing sample is "
                    "included — redacted sample values, to whatever webhook or mailbox "
                    "the operator configured. That endpoint's own location is outside "
                    "DataQ's knowledge, so this is a transfer whose destination only "
                    "the operator can attest to."
                ),
            ),
        ),
        # TWO distinct LLM vectors: the unbuilt outbound one was listed while the LIVE
        # inbound one — third-party AI clients reading through /mcp — was NOT.
        ExternalTransfer(
            name="mcp_ai_clients",
            enabled=mcp_enabled(settings),
            detail=_zero_sample_detail(
                zero_sample=zero_sample,
                on=(
                    "Zero-sample privacy mode is ON: /mcp serves run results and check "
                    "configuration to whatever AI client holds a valid PAT, but never a "
                    "failing-row sample — aggregate counts only."
                ),
                off=(
                    "The /mcp surface serves run results, redacted failing samples and "
                    "check configuration to whatever AI client holds a valid PAT — "
                    "Claude Desktop, Copilot, Cursor. The model provider behind that "
                    "client, and its jurisdiction, are chosen by the token holder and "
                    "are outside DataQ's knowledge. This is a live transfer path today, "
                    "not a future one, and it is the more consequential of the two "
                    "LLM entries here."
                ),
            ),
        ),
        _llm_intelligence_transfer(db),
        ExternalTransfer(
            name="signin_email",
            enabled=bool(settings.auth_email_smtp_host),
            detail=(
                "Email-OTP sign-in (ADR 0032) sends one-time codes to user "
                "addresses through the configured SMTP relay. It carries account "
                "identifiers — personal data under GDPR Art 4(1) — rather than "
                "warehouse content, and the relay is operator-chosen."
            ),
        ),
        ExternalTransfer(
            name="secret_store",
            enabled=settings.secret_store not in {"redis", "memory"},
            detail=(
                f"Warehouse credentials are held in the '{settings.secret_store}' "
                "backend. Not customer data, but a remote store is a location "
                "outside the app's own region if configured that way — and the "
                "credentials it holds unlock the systems the customer data lives in."
            ),
        ),
        ExternalTransfer(
            name="telemetry",
            enabled=bool(
                settings.applicationinsights_connection_string
                or settings.otel_exporter_otlp_endpoint
            ),
            detail=(
                "Traces and logs to the configured backend. PII is redacted at the "
                "logger (core/logging.py), so this carries operational metadata "
                "rather than warehouse values — but the sink is chosen by the "
                "operator and may sit in another jurisdiction."
            ),
        ),
        _usage_telemetry_transfer(db, settings),
        _openlineage_transfer(),
        _tamper_anchor_transfer(settings),
    ]
    return DeploymentPostureRead(
        region=settings.deployment_region or None,
        zero_sample_mode=zero_sample,
        zero_sample_source=privacy_settings_service.source(db),
        external_transfers=transfers,
    )


# ───────── data-subject-rights machinery (G2 / #432, GDPR Art 15/17/20, CCPA) ─────────


class DataSubjectRequest(ApiRequestModel):
    """The (column, value) pair identifying a subject's warehouse row — DataQ has
    no people-table, so this IS the subject identifier.
    """

    column: str
    value: str


class DataSubjectMatch(ApiModel):
    result_id: UUID
    run_id: UUID
    suite_id: UUID
    suite_name: str
    check_id: UUID
    check_name: str
    created_at: datetime
    matched_in: list[str]
    #: Deliberately UNREDACTED — this endpoint IS the subject's own access/export
    #: right (GDPR Art 15/20); the read-path redaction ladder exists to protect
    #: OTHER people's data from an unrelated viewer, not this one.
    sample_failures: dict[str, Any] | None
    observed_value: dict[str, Any] | None


class DataSubjectIncidentMatch(ApiModel):
    """An incident whose stored evidence snapshot carries the subject's value — a third
    persisted copy, outside the retention clock, that `results` matching cannot see.
    """

    incident_id: UUID
    suite_id: UUID
    suite_name: str
    check_id: UUID
    check_name: str
    status: str
    created_at: datetime
    observed_value: dict[str, Any] | None


class DataSubjectExportResponse(ApiModel):
    column: str
    value: str
    #: Results + incident snapshots together; the two lists below say where.
    match_count: int
    matches: list[DataSubjectMatch]
    incident_match_count: int
    incident_matches: list[DataSubjectIncidentMatch]


@router.post(
    "/data-subject-requests/export",
    response_model=DataSubjectExportResponse,
    summary="Export a data subject's captured sample data (admin only, GDPR Art 15/20)",
)
def export_data_subject(
    payload: DataSubjectRequest,
    current_user: Annotated[User, Depends(require_workspace_admin)],
    db: Annotated[Session, Depends(get_db)],
) -> DataSubjectExportResponse:
    """Workspace-wide export of every captured sample cell naming
    `column` = `value` — the access/portability half of the subject-rights
    machinery. Returns unredacted data by design (see `DataSubjectMatch`), so this
    is deliberately Admin-only, same tier as a connection credential.
    """
    matches = data_subject_requests.find_matching_results(
        db, column=payload.column, value=payload.value
    )
    incident_matches = data_subject_requests.find_matching_incidents(
        db, column=payload.column, value=payload.value
    )
    audit_service.record_access(
        db,
        action="data_subject_request.export",
        entity_type="data_subject_request",
        entity_id=None,
        actor=current_user,
        exposed=bool(matches or incident_matches),
        detail={
            "column": payload.column,
            "match_count": len(matches) + len(incident_matches),
            "incident_match_count": len(incident_matches),
        },
    )
    return DataSubjectExportResponse(
        column=payload.column,
        value=payload.value,
        match_count=len(matches) + len(incident_matches),
        incident_match_count=len(incident_matches),
        incident_matches=[
            DataSubjectIncidentMatch(
                incident_id=mi.incident_id,
                suite_id=mi.suite_id,
                suite_name=mi.suite_name,
                check_id=mi.check_id,
                check_name=mi.check_name,
                status=mi.status,
                created_at=mi.created_at,
                observed_value=mi.observed_value,
            )
            for mi in incident_matches
        ],
        matches=[
            DataSubjectMatch(
                result_id=m.result_id,
                run_id=m.run_id,
                suite_id=m.suite_id,
                suite_name=m.suite_name,
                check_id=m.check_id,
                check_name=m.check_name,
                created_at=m.created_at,
                matched_in=list(m.matched_in),
                sample_failures=m.sample_failures,
                observed_value=m.observed_value,
            )
            for m in matches
        ],
    )


class DataSubjectErasureResponse(ApiModel):
    column: str
    value: str
    #: Results + incident evidence snapshots together (#1795); the per-store
    #: breakdown follows so "erased" never silently means "erased from results only".
    matched_count: int
    erased_count: int
    matched_result_count: int
    erased_result_count: int
    matched_incident_count: int
    erased_incident_count: int


@router.post(
    "/data-subject-requests/erase",
    response_model=DataSubjectErasureResponse,
    summary="Erase a data subject's captured sample data (admin only, GDPR Art 17 / CCPA delete)",
)
def erase_data_subject(
    payload: DataSubjectRequest,
    current_user: Annotated[User, Depends(require_workspace_admin)],
    db: Annotated[Session, Depends(get_db)],
) -> DataSubjectErasureResponse:
    """Workspace-wide, on-demand erasure of every captured sample cell naming
    `column` = `value` — surgical (only the matching row/cell), not a blanket purge;
    see `data_subject_requests.erase_matching_results`. Runs synchronously and
    records one `audit_events` row inside the same transaction as the scrub, so a
    failed write leaves nothing behind and an applied one cannot go unrecorded
    (mirrors the ADR 0041 phase-1 mutation pattern).
    """
    summary = data_subject_requests.erase_matching_results(
        db, column=payload.column, value=payload.value
    )
    audit_service.record(
        db,
        action="data_subject_request.erase",
        entity_type="data_subject_request",
        entity_id=None,
        actor=current_user,
        after={
            "column": payload.column,
            "matched_count": len(summary.matched_result_ids) + len(summary.matched_incident_ids),
            "erased_count": summary.erased_count + summary.erased_incident_count,
            "matched_incident_count": len(summary.matched_incident_ids),
            "erased_incident_count": summary.erased_incident_count,
        },
    )
    db.commit()
    return DataSubjectErasureResponse(
        column=payload.column,
        value=payload.value,
        matched_count=len(summary.matched_result_ids) + len(summary.matched_incident_ids),
        erased_count=summary.erased_count + summary.erased_incident_count,
        matched_result_count=len(summary.matched_result_ids),
        erased_result_count=summary.erased_count,
        matched_incident_count=len(summary.matched_incident_ids),
        erased_incident_count=summary.erased_incident_count,
    )
