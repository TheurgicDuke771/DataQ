import uuid
from collections.abc import Iterable
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    String,
    Table,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from backend.app.db.base import Base

# ── Status / type value sets (TEXT + CHECK; not native PG enums for migration ergonomics) ──
CONNECTION_TYPES = (
    "snowflake",
    "adls_gen2",
    "s3",
    "gcs",
    "unity_catalog",
    "iceberg",
    "postgres",
    "mysql",
    "trino",
    "mssql",
    "athena",
    "redshift",
    "bigquery",
    "adf",
    "airflow",
    "dbt",
)
RUN_STATUSES = ("queued", "running", "succeeded", "failed", "cancelled")
# Severity tiers (ADR 0005) bear health-score weight; operational statuses (#122) carry NO weight
# and MUST be excluded from the health-score N.
RESULT_SEVERITY_TIERS = ("pass", "warn", "fail", "critical")
# Backwards-compatible alias (was private until #889).
_RESULT_SEVERITY_TIERS = RESULT_SEVERITY_TIERS
RESULT_OPERATIONAL_STATUSES = ("skip", "error")
RESULT_STATUSES = _RESULT_SEVERITY_TIERS + RESULT_OPERATIONAL_STATUSES
# Failing tiers → rank, worst last — the ONE shared run-outcome ordering (#655); distinct from the
# ADR 0005 health-penalty weights in dashboard_service.
SEVERITY_RANK: dict[str, int] = {
    tier: rank for rank, tier in enumerate((t for t in _RESULT_SEVERITY_TIERS if t != "pass"), 1)
}
# The failing-tier set, single-sourced with the rank order; alerting imports it.
FAILING_TIERS: tuple[str, ...] = tuple(SEVERITY_RANK)


def worst_severity(statuses: Iterable[str]) -> str | None:
    """Highest failing tier present (``critical`` > ``fail`` > ``warn``) or ``None``
    when none breached — `pass`/`skip`/`error` never rank (#655).
    """
    present = [s for s in statuses if s in FAILING_TIERS]
    return max(present, key=lambda s: SEVERITY_RANK[s]) if present else None


# Monitor-kind discriminator (ADR 0012; `comparison` per ADR 0014/0015).
CHECK_KINDS = (
    "expectation",
    "freshness",
    "volume",
    "schema_drift",
    "anomaly",
    "comparison",
    "aggregate",
    "pii_drift",
)
COMPARISON_KIND = "comparison"
# Persisted column classifications below the warehouse-tag floor (ADR 0049). `profiler` is the
# only source today; the governance-catalog pull (#1690) is the next. Only `sensitive` is ever
# persisted — a detection can add masking and never clear a column.
CLASSIFICATION_SOURCES = ("profiler",)
CLASSIFICATION_VERDICTS = ("sensitive",)
CLASSIFICATION_DETECTORS = ("email", "encoded")
# Check engines (ADR 0036) — WHO evaluates, orthogonal to `kind`.
CHECK_ENGINES = ("gx", "dmf", "dqx", "dataplex")

# Who created a suite or check (ADR 0047): a person, the coverage loop, or an accepted suggestion.
SUITE_ORIGINS = ("user", "auto")
CHECK_ORIGINS = ("user", "auto", "suggestion", "contract")
#: A check derived from a data-contract clause (ADR 0052); `checks.contract_ref` names the clause.
CONTRACT_CHECK_ORIGIN = "contract"
#: Externally evaluated tests imported from an orchestration provider (ADR 0057). Deliberately NOT
#: in the vocabularies above, which authoring, the run path and telemetry accept: only the DB
#: constraints admit them, and only the importer writes them. The three always go together.
IMPORTED_ORIGIN = "imported"
IMPORTED_KIND = "imported"
EXTERNAL_ENGINE = "external"
GX_ENGINE = "gx"
# DQ dimensions (ADR 0038) — third axis, orthogonal to `kind` and `engine`.
DQ_DIMENSIONS = (
    "accuracy",
    "completeness",
    "consistency",
    "integrity",
    "timeliness",
    "uniqueness",
    "validity",
)
PIPELINE_RUN_STATUSES = ("queued", "running", "succeeded", "failed", "cancelled")
ORCHESTRATION_PROVIDERS = ("adf", "airflow", "dbt")
# Orchestration providers with several connections per env, by the config key that tells them
# apart (ADR 0029). Must agree with each provider's `multiple_per_env` and `resource_config_key`;
# every other provider keeps one connection per (type, env).
MULTI_CONNECTION_ORCHESTRATION_KEYS = {"dbt": "project_name"}
SINGLE_CONNECTION_ORCHESTRATION_PROVIDERS = tuple(
    p for p in ORCHESTRATION_PROVIDERS if p not in MULTI_CONNECTION_ORCHESTRATION_KEYS
)
# ADR 0051: a suite's own success is a trigger source but NOT an orchestration provider — no
# connection type, no pipeline_runs row, no poller. Only `trigger_bindings` and the run marker
# know this value.
SUITE_TRIGGER_PROVIDER = "suite"
TRIGGER_PROVIDERS = (*ORCHESTRATION_PROVIDERS, SUITE_TRIGGER_PROVIDER)
#: `runs.triggered_by` prefix of a test-results import run (ADR 0057), not a binding provider:
#: `import:<provider>:<job>:<invocation_id>`. The dedup index covers it with the providers.
IMPORT_RUN_PREFIX = "import"
PIPELINE_RUN_ID_MAX_LENGTH = 256
PIPELINE_FAILURE_REASON_MAX_LENGTH = 2048
#: The longest marker is the import's: its prefix and provider, then two such ids.
TRIGGERED_BY_MAX_LENGTH = 576
#: Predicate of the partial unique index `uq_runs_suite_triggered_by` (#308): one run per suite
#: and marker, for every provider's marker and the import's. `orchestration_service` names it in
#: ON CONFLICT, so the two cannot drift.
RUN_DEDUP_PREDICATE = " OR ".join(
    f"triggered_by LIKE '{prefix}:%'" for prefix in (*TRIGGER_PROVIDERS, IMPORT_RUN_PREFIX)
)
PERMISSIONS = ("view", "edit", "admin")
# Coarse workspace roles (ADR 0033) — orthogonal to per-suite PERMISSIONS; neither replaces the
# other.
ADMIN_ROLE = "admin"
DEFAULT_WORKSPACE_ROLE = "member"
VIEWER_ROLE = "viewer"
WORKSPACE_ROLES = (ADMIN_ROLE, DEFAULT_WORKSPACE_ROLE, VIEWER_ROLE)
# How a `workspace_members` row got there (ADR 0043 decision 8): a deliberate admin add, or the
# provisional first-write import of existing users, which stays flagged until an admin confirms it.
WORKSPACE_MEMBER_SOURCES = ("admin", "auto_import")
ADMIN_MEMBER_SOURCE = "admin"
AUTO_IMPORT_MEMBER_SOURCE = "auto_import"
ENVS = ("dev", "qa", "uat", "prod")
# Per-suite alert threshold: 'fail' = fail/critical only, 'warn' = warn+, 'always' = all.
ALERT_ON_POLICIES = ("fail", "warn", "always")
# Reusable notification channels (#1514) — a destination, not a routing policy (that stays on
# SuiteNotification).
NOTIFICATION_CHANNEL_TYPES = ("teams", "slack", "email", "webhook")
# The last delivery outcome of one alert destination for one suite (#2639).
DELIVERY_OUTCOMES = ("delivered", "failed", "skipped")

# Incident lifecycle (ADR 0034 decision 4, #761): open → acknowledged → resolved; a resolved row
# never reopens (a new incident links via `prior_incident_id`).
INCIDENT_STATUSES = ("open", "acknowledged", "resolved")
# In-app notification severities: the run's worst result tier, or `error` for a run that
# failed to execute at all (an operational failure has no result tier).
NOTIFICATION_SEVERITIES = (*RESULT_SEVERITY_TIERS, "error")
#: A feed entry's kind (ADR 0056): a run alert, or an owner-routing entry for an incident.
NOTIFICATION_KINDS = ("run", "incident_owner", "incident_downstream", "incident_assigned")
INCIDENT_ACTIVE_STATUSES = ("open", "acknowledged")
# Why an incident was resolved (ADR 0047 §8); NULL = not said. `false_positive` feeds the
# false-positive rate shown beside coverage.
INCIDENT_RESOLUTIONS = ("fixed", "expected_change", "false_positive")
# Automatic-coverage review queue (ADR 0047 §4).
SUGGESTION_SOURCES = ("profile", "llm")
SUGGESTION_STATUSES = ("pending", "accepted", "rejected")
# Who resolved: a user, or the engine on the first passing result. NULL until resolved.
INCIDENT_RESOLVED_BY = ("user", "auto")
# Declared seasonal periods (ADR 0048 decision 5): a month-and-day range every year, or one
# explicit date range.
SEASONAL_PERIOD_KINDS = ("recurring", "dated")


def _uuid_pk() -> Mapped[uuid.UUID]:
    return mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )


def _created_at() -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


def _updated_at() -> Mapped[datetime]:
    return mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


def _in_check(column: str, values: tuple[str, ...], name: str) -> CheckConstraint:
    quoted = ", ".join(f"'{v}'" for v in values)
    return CheckConstraint(f"{column} IN ({quoted})", name=name)


class User(Base):
    """A human identity — one row per normalized email. `aad_object_id` is nullable
    (OTP users have none, ADR 0032) and despite the name holds ANY OIDC issuer's
    subject claim (a rename is a breaking schema change); `oidc_issuer` disambiguates.
    """

    __tablename__ = "users"
    # lower(email) unique INDEX — Postgres can't express a unique constraint over an expression.
    __table_args__ = (
        Index("uq_users_email_lower", text("lower(email)"), unique=True),
        _in_check("role", WORKSPACE_ROLES, "role_valid"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    aad_object_id: Mapped[str | None] = mapped_column(String(64), nullable=True, unique=True)
    # Issuer that authenticated this row; descriptive pairing, not an identity key.
    oidc_issuer: Mapped[str | None] = mapped_column(String(512), nullable=True)
    email: Mapped[str] = mapped_column(String(320), nullable=False)
    display_name: Mapped[str | None] = mapped_column(String(256))
    # True once self-set via PATCH /me (#1139); while False, sign-in paths may sync the name from
    # token claims — once True they never overwrite it.
    display_name_override: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    # Stored half of workspace-admin (ADR 0033, #740); WORKSPACE_ADMIN_EMAILS is only a bootstrap
    # seed + break-glass.
    role: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=text(f"'{DEFAULT_WORKSPACE_ROLE}'")
    )
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()


class WorkspaceMember(Base):
    """An address admitted to this workspace — ADR 0043.

    Deliberately has no FK to `users`: a member is admitted before any user row
    exists, and the row must outlive an offboarded user. The table's own
    emptiness is the enforcement switch — empty means every door behaves exactly
    as it did before this table existed.
    """

    __tablename__ = "workspace_members"
    __table_args__ = (
        Index("uq_workspace_members_email_lower", text("lower(email)"), unique=True),
        _in_check("initial_role", WORKSPACE_ROLES, "workspace_member_initial_role_valid"),
        _in_check("source", WORKSPACE_MEMBER_SOURCES, "workspace_member_source_valid"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    email: Mapped[str] = mapped_column(String(320), nullable=False)
    #: Seeds the `users` row on first sign-in, new-row branch only (ADR 0043 decision 9).
    initial_role: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=text(f"'{DEFAULT_WORKSPACE_ROLE}'")
    )
    source: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=text(f"'{ADMIN_MEMBER_SOURCE}'")
    )
    #: NULL for an auto-imported row, and for an inviter whose own account was erased.
    invited_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = _created_at()


class ApiKey(Base):
    """A DataQ-issued PAT (ADR 0026 phase 1, #461). Only the SHA-256 digest is stored
    (never in the SecretStore); authenticates as its owner through `get_current_user`,
    inheriting the owner's grants — no separate authz model.
    """

    __tablename__ = "api_keys"
    # Unique INDEX, not constraint: a constraint would be auto-named differently in create_all test
    # DBs vs prod (#990 parity), and code keying on constraint names would diverge.
    __table_args__ = (Index("uq_api_keys_key_hash", "key_hash", unique=True),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    # First characters of the token (`dq_live_ab12`) — safe to list/log.
    key_prefix: Mapped[str] = mapped_column(String(16), nullable=False)
    key_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()


class UserSession(Base):
    """An email-OTP browser session (ADR 0032 decision 3): opaque `dq_sess_` token,
    SHA-256 digest stored. No refresh pair — fixed `expires_at`, re-running OTP is the
    refresh; expiry/revocation enforced at the auth seam on every resolve. Named
    `UserSession` because `Session` collides with SQLAlchemy's.
    """

    __tablename__ = "sessions"
    # Unique INDEX, not constraint — same #990 name-parity reason as ApiKey; doubles as the O(1)
    # auth lookup index.
    __table_args__ = (Index("uq_sessions_token_hash", "token_hash", unique=True),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # SHA-256, not a KDF: high-entropy machine token, per-request verify must stay an indexed lookup
    # (ADR 0026 rationale).
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()


class OtpCode(Base):
    """A one-time email sign-in code (ADR 0032 decision 4). The protection is the
    caps (TTL, single use, MAX_ATTEMPTS, supersede-on-re-request), not the hash.
    Keyed on normalized email and deliberately NOT FK'd to `users` — a code is
    requested before any user row need exist. `consumed_at` = redeemed OR superseded.
    """

    __tablename__ = "otp_codes"
    __table_args__ = (Index("ix_otp_codes_email_created_at", "email", "created_at"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    email: Mapped[str] = mapped_column(String(320), nullable=False)
    code_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Incremented by an atomic UPDATE … RETURNING *before* the comparison, so two concurrent guesses
    # can't share one pre-increment value (otp_service.verify_code).
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    created_at: Mapped[datetime] = _created_at()


#: Longest tag name. A later `key:value` form fits inside it (the column is plain text with a
#: unique index, so widening the grammar is a validator change, not a migration).
TAG_NAME_MAX_LENGTH = 64


class Tag(Base):
    """A workspace-shared label (#888). Flat names in v1, stored normalized (lower-case,
    single-spaced) so `Finance` and `finance` are one tag. Assignments live in one join table per
    entity — real FKs, CASCADE both ways — never a polymorphic `(entity_type, entity_id)` row.
    """

    __tablename__ = "tags"

    id: Mapped[uuid.UUID] = _uuid_pk()
    name: Mapped[str] = mapped_column(String(TAG_NAME_MAX_LENGTH), nullable=False, unique=True)
    created_at: Mapped[datetime] = _created_at()


def _tag_join_table(name: str, entity_table: str, entity_column: str) -> Table:
    """`<entity>_tags(<entity>_id, tag_id)`: deleting the entity or the tag deletes the row."""
    return Table(
        name,
        Base.metadata,
        Column(
            entity_column,
            UUID(as_uuid=True),
            ForeignKey(f"{entity_table}.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        Column(
            "tag_id",
            UUID(as_uuid=True),
            ForeignKey("tags.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        Index(f"ix_{name}_tag_id", "tag_id"),
    )


suite_tags = _tag_join_table("suite_tags", "suites", "suite_id")
asset_tags = _tag_join_table("asset_tags", "assets", "asset_id")
connection_tags = _tag_join_table("connection_tags", "connections", "connection_id")
check_tags = _tag_join_table("check_tags", "checks", "check_id")


def _tags_relationship(secondary: Table) -> Mapped[list[Tag]]:
    # `passive_deletes`: the FK cascade removes the rows, so the ORM never has to load them to
    # delete an entity. Sorted by name so every read surface lists tags in one order.
    return relationship(Tag, secondary=secondary, order_by=Tag.name, passive_deletes=True)


class TaggedMixin:
    """`tag_names` for the audit allow-lists and the read models (#888)."""

    tags: Mapped[list[Tag]]

    @property
    def tag_names(self) -> list[str]:
        return [tag.name for tag in self.tags]


class Asset(TaggedMixin, Base):
    """A first-class data asset (ADR 0034): the browse/reason grain; suites stay the
    execution/authz grain. Identity = the OpenLineage dataset naming spec, adopted
    verbatim — (namespace, name) unique; DEV/QA accounts are DISTINCT assets by design.
    `connection_id` is a provenance hint, not identity (SET NULL on delete).
    """

    __tablename__ = "assets"
    __table_args__ = (
        UniqueConstraint("namespace", "name", name="uq_assets_namespace_name"),
        CheckConstraint(
            "auto_coverage_config IS NULL OR jsonb_typeof(auto_coverage_config) = 'object'",
            name="auto_coverage_config_is_object",
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    namespace: Mapped[str] = mapped_column(Text, nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    # Metadata, not identity (the OL spec keys namespace on physical isolation).
    env: Mapped[str | None] = mapped_column(String(16))
    connection_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("connections.id", ondelete="SET NULL")
    )
    #: Warehouse-native column classification (G3, #433): the governance FLOOR of the redaction
    #: ladder — a rung no suite policy can lift.
    column_tags: Mapped[dict[str, str] | None] = mapped_column(JSONB)
    #: Distinguishes "never looked" from "looked and found none" for auditors.
    column_tags_refreshed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    #: When a profile of this asset's own target last fed the profiler classification source
    #: (ADR 0049) — the same "never looked" vs "looked and found none" distinction for the
    #: `asset_column_classifications` rows.
    detected_classifications_refreshed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    owner_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    # Set only via the workspace-Admin-only PATCH /assets/{id} (#760).
    description: Mapped[str | None] = mapped_column(Text)
    # Left out of its connection's automatic coverage (ADR 0047).
    auto_coverage_excluded: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    # This table's own sensitivity for its automatic baselines; NULL = the workspace setting.
    auto_coverage_config: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    first_seen: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    last_seen: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    tags: Mapped[list[Tag]] = _tags_relationship(asset_tags)


class Connection(TaggedMixin, Base):
    __tablename__ = "connections"
    __table_args__ = (
        _in_check("type", CONNECTION_TYPES, "type_valid"),
        _in_check("env", ENVS, "env_valid"),
        UniqueConstraint("name", "env", name="uq_connections_name_env"),
        # ADF and Airflow are singletons per (type, env) (ADR 0004); dbt repeats per env, one
        # connection per project (ADR 0029). Datasources may repeat freely.
        Index(
            "uq_connections_orchestrator_single_type_env",
            "type",
            "env",
            unique=True,
            postgresql_where=text(
                "type IN ("
                + ", ".join(f"'{p}'" for p in SINGLE_CONNECTION_ORCHESTRATION_PROVIDERS)
                + ")"
            ),
        ),
        Index(
            "uq_connections_dbt_env_project",
            "type",
            "env",
            text("(config ->> 'project_name')"),
            unique=True,
            postgresql_where=text("type = 'dbt'"),
        ),
        Index("ix_connections_created_by", "created_by"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    type: Mapped[str] = mapped_column(String(32), nullable=False)
    env: Mapped[str] = mapped_column(String(16), nullable=False)
    config: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    # Nullable by design: NULL during the row-flush→secret-write window and for credential-less auth
    # modes (managed identity / IAM role, ADR 0010/0011).
    secret_ref: Mapped[str | None] = mapped_column(String(256))
    # Per-engine capability flags (ADR 0036 §3), probe-written; classified remediation only, never
    # raw exception text.
    engine_capabilities: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    #: Provenance, not lifecycle ownership — SET NULL; RESTRICT would make a user un-erasable (GDPR
    #: Art 17, #432/#1319).
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()

    # ── Poll health (#828): a failing poll as a fact about the connection ──── NULL on non-
    # orchestration / never-polled rows = "unknown", never healthy.
    last_polled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Classified, redaction-safe reason — never raw exception text (#536 precedent).
    last_poll_error: Mapped[str | None] = mapped_column(String(512))
    # Consecutive failures, reset on success; a counter (not a bool) so the UI can say "failing for
    # ~6 days" and thresholds can ride on it.
    consecutive_poll_failures: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    # When a FAILING alert was actually DELIVERED (#843); NULL = none outstanding.
    health_alerted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # ── Credential expiry (#838) ────────────────────────────────────────────── Derived CACHE of
    # the credential's self-stated expiry.
    credential_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Stamped on every read attempt (#1024): NULL here = never looked; set here + NULL above =
    # looked, genuinely no expiry.
    credential_expiry_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # ── Datasource credential health (#1697) ───────────────────────────────── Written at the ONE
    # credential-use seam (`services.credential_health`), never per adapter. Both timestamps NULL =
    # the credential has not been used since the signal shipped → "unknown", never healthy.
    last_auth_failure_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_auth_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Consecutive credential rejections, reset by any successful use; a counter, not a bool, so the
    # UI can age the failure the way `consecutive_poll_failures` does.
    consecutive_auth_failures: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    # Classified, redaction-safe (mirrors `last_poll_error`) — never raw driver text.
    last_auth_error: Mapped[str | None] = mapped_column(String(512))

    # ── Warehouse-native lineage refresh state (#858) ──────────────────────────── All NULL on a
    # connection never refreshed and on non-warehouse types.
    lineage_watermark: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Last refresh time + answering tier (`LineageTier`), so the UI can qualify the graph instead of
    # showing a bare empty state (#828).
    lineage_last_refresh_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lineage_last_tier: Mapped[str | None] = mapped_column(String(64))
    lineage_degraded_reason: Mapped[str | None] = mapped_column(String(512))
    # Classified, redaction-safe (mirrors last_poll_error). NULL = last refresh ran.
    lineage_last_error: Mapped[str | None] = mapped_column(String(512))
    # #1236: when the cache was last PRUNED against an observation — the prune-suspension
    # clock. NULL means no prune has ever been recorded (the backstop does not fire on it).
    lineage_last_authoritative_refresh_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )

    # ── Inventory-sync outcome state (#1104), mirrors lineage_last_* ───────────── (the connection
    # test's SELECT 1 never exercises the enumeration query).
    inventory_sync_last_attempted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    # Classified, redaction-safe. NULL means the last attempt succeeded.
    inventory_sync_last_error: Mapped[str | None] = mapped_column(String(512))
    # Start of the CURRENT failure streak ("failing since <ts>"); set on the first failure after a
    # success, cleared on the next success, NULL while healthy.
    inventory_sync_failing_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # ── Zero-table enumeration state (#1242) ───────────────────────────────────── Zero tables is
    # NOT an error (INFORMATION_SCHEMA is privilege-filtered; an empty DB is legitimate).
    inventory_sync_last_table_count: Mapped[int | None] = mapped_column(Integer)
    # Set when the count drops N>0 → 0, untouched while it stays 0, cleared when >0.
    inventory_sync_zero_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    tags: Mapped[list[Tag]] = _tags_relationship(connection_tags)


class ConnectionVersion(Base):
    """Immutable snapshot of a connection's editable, NON-secret state, written on
    create and each successful name/config update. The credential is never copied —
    a rotation records NO version. `version_no` is a per-connection sequence from 1;
    rows cascade-delete with the connection but survive their author (SET NULL).
    """

    __tablename__ = "connection_versions"
    __table_args__ = (
        UniqueConstraint("connection_id", "version_no", name="uq_connection_versions_conn_version"),
        Index("ix_connection_versions_connection_id", "connection_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    connection_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("connections.id", ondelete="CASCADE"), nullable=False
    )
    version_no: Mapped[int] = mapped_column(Integer, nullable=False)
    # type/env are immutable but snapshotted for a self-contained record.
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    type: Mapped[str] = mapped_column(String(32), nullable=False)
    env: Mapped[str] = mapped_column(String(16), nullable=False)
    config: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    changed_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = _created_at()
    # Set by a redaction (#685), which also empties `config`; NULL on every other row. The flag is
    # a column, not a marker inside the JSONB, so no user-supplied config can look redacted.
    redacted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    redacted_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )

    author: Mapped["User | None"] = relationship(foreign_keys=[changed_by])
    redactor: Mapped["User | None"] = relationship(foreign_keys=[redacted_by])

    @property
    def changed_by_name(self) -> str | None:
        """Author display name/email, or None for a system actor / removed user.
        Callers that serialize this must `selectinload(ConnectionVersion.author)`.
        """
        return (self.author.display_name or self.author.email) if self.author else None

    @property
    def redacted(self) -> bool:
        """True once the snapshot's ``config`` was emptied by a redaction (#685)."""
        return self.redacted_at is not None

    @property
    def redacted_by_name(self) -> str | None:
        """Redactor display name/email, or None for a removed user / an unredacted row."""
        return (self.redactor.display_name or self.redactor.email) if self.redactor else None


class Contract(Base):
    """One VERSION of a data contract (ADR 0052): the ODCS document as imported, verbatim, in
    `spec`, plus what the translation could not enforce in `unmapped`. Identity is the standard's
    own `id` + `version`; `name` is display only. A new version is a new row; nothing is edited
    in place. Deleting a row unlinks its suites (SET NULL) and never deletes a suite or a result.
    """

    __tablename__ = "contracts"
    __table_args__ = (
        UniqueConstraint("odcs_id", "version", name="uq_contracts_odcs_id_version"),
        Index("ix_contracts_created_by", "created_by"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    #: The document's required `id` (ODCS §fundamentals) — stable across renames and versions.
    odcs_id: Mapped[str] = mapped_column(String(256), nullable=False)
    name: Mapped[str] = mapped_column(String(256), nullable=False)
    version: Mapped[str] = mapped_column(String(64), nullable=False)
    #: Mirrors the document's `status` as text, as the standard does.
    status: Mapped[str | None] = mapped_column(String(32))
    domain: Mapped[str | None] = mapped_column(String(256))
    tenant: Mapped[str | None] = mapped_column(String(256))
    #: The `apiVersion` the document declared (`v3.2.0`), not the schema it was validated with.
    api_version: Mapped[str] = mapped_column(String(16), nullable=False)
    spec: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    #: `[{object, property, rule_id, field, reason, clause}]` — every clause no check enforces.
    unmapped: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    #: Provenance, not ownership — SET NULL (GDPR Art 17, #1319).
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()

    suites: Mapped[list["Suite"]] = relationship(back_populates="contract")


class Suite(TaggedMixin, Base):
    __tablename__ = "suites"
    __table_args__ = (
        Index("ix_suites_connection_id", "connection_id"),
        Index("ix_suites_created_by", "created_by"),
        Index("ix_suites_asset_id", "asset_id"),
        Index("ix_suites_contract_id", "contract_id"),
        _in_check("origin", (*SUITE_ORIGINS, IMPORTED_ORIGIN), "suite_origin_valid"),
        # One automatic suite per asset (ADR 0047).
        Index(
            "uq_suites_auto_per_asset",
            "asset_id",
            unique=True,
            postgresql_where=text("origin = 'auto'"),
        ),
        # One imported suite per asset (ADR 0057).
        Index(
            "uq_suites_imported_per_asset",
            "asset_id",
            unique=True,
            postgresql_where=text("origin = 'imported'"),
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    description: Mapped[str | None] = mapped_column(String(1024))
    connection_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("connections.id"), nullable=False
    )
    # Datasource-shaped run target (#215), resolved by `run_target.resolve_target`.
    target: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    # Asset the target resolves to (ADR 0034); fail-soft NULL rather than blocking the save.
    asset_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("assets.id", ondelete="SET NULL")
    )
    # Column-redaction policy for failing-row samples (#415): `{"identifier_column": str,
    # "pii_columns": [str]}` — identifier always shown, pii always masked.
    column_policy: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    # 'auto' = created and maintained by the coverage loop (ADR 0047).
    origin: Mapped[str] = mapped_column(String(16), nullable=False, server_default=text("'user'"))
    # Coverage-loop bookkeeping for an automatic suite: checks a person deleted (never recreated)
    # and gaps it recorded instead of guessing. NULL on user suites.
    auto_state: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    # The data contract this suite enforces and the ODCS schema object it stands for (ADR 0052).
    # Set and cleared together by the service; the FK's SET NULL is the backstop, not the mechanism.
    contract_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("contracts.id", ondelete="SET NULL")
    )
    contract_object: Mapped[str | None] = mapped_column(String(256))
    #: Provenance, not lifecycle ownership — SET NULL; RESTRICT would make a user un-erasable (GDPR
    #: Art 17, #432/#1319).
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()

    checks: Mapped[list["Check"]] = relationship(
        back_populates="suite", cascade="all, delete-orphan"
    )
    contract: Mapped["Contract | None"] = relationship(back_populates="suites")
    tags: Mapped[list[Tag]] = _tags_relationship(suite_tags)


class Check(TaggedMixin, Base):
    __tablename__ = "checks"
    __table_args__ = (
        _in_check("kind", (*CHECK_KINDS, IMPORTED_KIND), "kind_valid"),
        _in_check("engine", (*CHECK_ENGINES, EXTERNAL_ENGINE), "engine_valid"),
        _in_check("dimension", DQ_DIMENSIONS, "dimension_valid"),
        _in_check("origin", (*CHECK_ORIGINS, IMPORTED_ORIGIN), "check_origin_valid"),
        # An imported check's test, unique per suite, so the import upserts (ADR 0057).
        Index(
            "uq_checks_imported_external_ref",
            "suite_id",
            text("(external_ref ->> 'unique_id')"),
            unique=True,
            postgresql_where=text("external_ref IS NOT NULL"),
        ),
        # ADR 0015: source ref presence ⇔ kind='comparison', DB-enforced so the run path can trust a
        # comparison row always has a source.
        CheckConstraint(
            "(kind = 'comparison') = (source_connection_id IS NOT NULL)",
            name="comparison_source_presence",
        ),
        Index("ix_checks_suite_id", "suite_id"),
        Index("ix_checks_source_connection_id", "source_connection_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    suite_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("suites.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(256), nullable=False)
    # Monitor-kind discriminator (ADR 0012); the run path dispatches on this.
    kind: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default=text("'expectation'")
    )
    # Evaluating engine (ADR 0036).
    engine: Mapped[str] = mapped_column(String(32), nullable=False, server_default=text("'gx'"))
    origin: Mapped[str] = mapped_column(String(16), nullable=False, server_default=text("'user'"))
    # Position among the suite's checks, 1-based, in the order they were authored (#1334).
    # Gaps are fine (a delete leaves one); NULL sorts last.
    ordinal: Mapped[int | None] = mapped_column(Integer)
    expectation_type: Mapped[str] = mapped_column(String(128), nullable=False)
    # DQ dimension (ADR 0038): derived at author time then STORED (SQL GROUP BY + override survival,
    # #889).
    dimension: Mapped[str | None] = mapped_column(String(32))
    # Comparison baseline connection (ADR 0015); non-NULL exactly for kind='comparison'.
    source_connection_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("connections.id", ondelete="RESTRICT")
    )
    # Optional severity thresholds (ADR 0005). NULL → plain pass/fail.
    warn_threshold: Mapped[Decimal | None] = mapped_column(Numeric)
    fail_threshold: Mapped[Decimal | None] = mapped_column(Numeric)
    critical_threshold: Mapped[Decimal | None] = mapped_column(Numeric)
    config: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    # Mute alerts until this moment (UTC); NULL/past = active.
    alert_snoozed_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # False = kept, with its history, but left out of every run (#2369).
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    # The contract clause this check enforces (ADR 0052): `{object, property, rule_id, field,
    # fingerprint}`. Outside `config` so the editor's wholesale config assignment cannot drop it;
    # NULL on every check that is not contract-derived.
    contract_ref: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    # The external test an imported check mirrors (ADR 0057): `{provider, unique_id, ...}`. NULL
    # on every check that is not imported.
    external_ref: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()

    suite: Mapped["Suite"] = relationship(back_populates="checks")
    tags: Mapped[list[Tag]] = _tags_relationship(check_tags)


class MonitorBaseline(Base):
    """The CURRENT reference state a stateful monitor kind diffs against (#592,
    ADR 0012) — UNIQUE per check; re-baseline REPLACES the row (history lives in
    `results`). One kind-shaped JSONB serves schema_drift and anomaly (#593).
    Shape metadata only, never row data — no PII / retention involvement.
    """

    __tablename__ = "monitor_baselines"
    __table_args__ = (
        UniqueConstraint("check_id", name="uq_monitor_baselines_check"),
        _in_check("kind", (*CHECK_KINDS, IMPORTED_KIND), "kind_valid"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    check_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("checks.id", ondelete="CASCADE"), nullable=False
    )
    # Denormalized for queryability; the check's kind is the authority.
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    baseline: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    captured_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    # NULL = captured automatically by the run path (first run of the check).
    captured_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()


class CheckSuggestion(Base):
    """A proposed rule for a covered table, waiting for a person (ADR 0047 §4).

    Rules that assert something about the data (not-null, unique, accepted values) are proposed,
    never created: accepting one creates the check, rejecting one is remembered, and the
    ``(suite_id, fingerprint)`` key stops the same rule being proposed again either way.
    """

    __tablename__ = "check_suggestions"
    __table_args__ = (
        _in_check("source", SUGGESTION_SOURCES, "suggestion_source_valid"),
        _in_check("status", SUGGESTION_STATUSES, "suggestion_status_valid"),
        UniqueConstraint("suite_id", "fingerprint", name="uq_check_suggestions_rule"),
        Index("ix_check_suggestions_suite_status", "suite_id", "status"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    suite_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("suites.id", ondelete="CASCADE"), nullable=False
    )
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=text("'pending'")
    )
    #: sha256 of the expectation type + canonical config: the rule's identity.
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    name: Mapped[str] = mapped_column(String(256), nullable=False)
    expectation_type: Mapped[str] = mapped_column(String(128), nullable=False)
    config: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    #: Why it was proposed, in words (e.g. "never null in 12,480 rows").
    rationale: Mapped[str | None] = mapped_column(Text)
    #: The check created on accept; NULL while pending, when rejected, or once that check is gone.
    check_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("checks.id", ondelete="SET NULL")
    )
    decided_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _created_at()


class CheckVersion(Base):
    """Immutable snapshot of a check's editable state, written on create and each
    update; source for the history drawer and restore (#283 — restore re-validates
    and records a NEW version; history is additive). `version_no` is a per-check
    sequence from 1; rows cascade-delete with the check, survive their author.
    """

    __tablename__ = "check_versions"
    __table_args__ = (
        UniqueConstraint("check_id", "version_no", name="uq_check_versions_check_version"),
        Index("ix_check_versions_check_id", "check_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    check_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("checks.id", ondelete="CASCADE"), nullable=False
    )
    version_no: Mapped[int] = mapped_column(Integer, nullable=False)
    # kind is immutable but snapshotted for a self-contained record.
    name: Mapped[str] = mapped_column(String(256), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    # Snapshotted so restore reproduces the evaluator (ADR 0036); deliberately NOT CHECK-constrained
    # — history must stay writable if the vocabulary changes.
    engine: Mapped[str] = mapped_column(String(32), nullable=False, server_default=text("'gx'"))
    expectation_type: Mapped[str] = mapped_column(String(128), nullable=False)
    # Snapshotted like every editable field; deliberately NOT CHECK-constrained here (a snapshot
    # records what was).
    dimension: Mapped[str | None] = mapped_column(String(32))
    # Plain UUID, deliberately NO FK (ADR 0015/0020): a snapshot must outlive a deleted source
    # connection, so history never blocks a connection delete.
    source_connection_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    config: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    warn_threshold: Mapped[Decimal | None] = mapped_column(Numeric)
    fail_threshold: Mapped[Decimal | None] = mapped_column(Numeric)
    critical_threshold: Mapped[Decimal | None] = mapped_column(Numeric)
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    changed_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = _created_at()
    # Set by a redaction (#685), which also empties `config`; NULL on every other row. The flag is
    # a column, not a marker inside the JSONB, so no user-supplied config can look redacted.
    redacted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    redacted_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )

    author: Mapped["User | None"] = relationship(foreign_keys=[changed_by])
    redactor: Mapped["User | None"] = relationship(foreign_keys=[redacted_by])

    @property
    def changed_by_name(self) -> str | None:
        """Author display name/email, or None for a system actor / removed user.
        Callers that serialize this must `selectinload(CheckVersion.author)`.
        """
        return (self.author.display_name or self.author.email) if self.author else None

    @property
    def redacted(self) -> bool:
        """True once the snapshot's ``config`` was emptied by a redaction (#685)."""
        return self.redacted_at is not None

    @property
    def redacted_by_name(self) -> str | None:
        """Redactor display name/email, or None for a removed user / an unredacted row."""
        return (self.redactor.display_name or self.redactor.email) if self.redactor else None


class Run(Base):
    __tablename__ = "runs"
    __table_args__ = (
        _in_check("status", RUN_STATUSES, "status_valid"),
        Index("ix_runs_suite_id", "suite_id"),
        Index("ix_runs_status", "status"),
        Index("ix_runs_asset_id", "asset_id"),
        # Health ranking (#999): mirrors datasource_health's per-suite LATERAL ORDER BY.
        Index(
            "ix_runs_suite_created",
            "suite_id",
            text("created_at DESC"),
            text("id DESC"),
        ),
        # Trigger-dedup race guard (#308): one suite run per orchestration event.
        Index(
            "uq_runs_suite_triggered_by",
            "suite_id",
            "triggered_by",
            unique=True,
            postgresql_where=text(RUN_DEDUP_PREDICATE),
        ),
        # #1715: `markers.triggered_runs` looks runs up by marker alone, which the index above
        # cannot serve (it leads with suite_id). IS NOT NULL, not the LIKE predicate: an IN of
        # non-null literals provably implies the former and not the latter.
        Index(
            "ix_runs_triggered_by",
            "triggered_by",
            postgresql_where=text("triggered_by IS NOT NULL"),
        ),
        # #1245: the `/runs` newest-first page order. Serves the unfiltered list (the default
        # Results read, which is `suite_id IN (<accessible suites>)` and so cannot use
        # `ix_runs_suite_created`) and, by filtered index scan, the `?status=` one.
        Index("ix_runs_created_id", text("created_at DESC"), text("id DESC")),
        # #2010: succeeded runs whose results are not yet in `result_status_hourly`. Normally
        # empty or a handful of rows, so finding them costs nothing whatever the history. The
        # predicate is TEXTUALLY the reader's and the sweep's WHERE.
        Index(
            "ix_runs_results_unrolled",
            "id",
            postgresql_where=text("status = 'succeeded' AND results_rolled_up_at IS NULL"),
        ),
        _in_check("recorded_worst_severity", FAILING_TIERS, "recorded_worst_severity_valid"),
        CheckConstraint(
            "recorded_checks_passed >= 0 AND recorded_checks_passed <= recorded_checks_total"
            " AND recorded_checks_total <= recorded_results_total",
            name="outcome_counts_valid",
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    # CASCADE (#540): runs (and results) die with the suite (ADR 0020 posture).
    suite_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("suites.id", ondelete="CASCADE"), nullable=False
    )
    # Stamped at dispatch (ADR 0034): records the asset the run actually ran against, never
    # rewritten by later target changes.
    asset_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("assets.id", ondelete="SET NULL")
    )
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    triggered_by: Mapped[str | None] = mapped_column(String(TRIGGERED_BY_MAX_LENGTH))
    # Captured at dispatch so cancel can revoke a still-queued task.
    celery_task_id: Mapped[str | None] = mapped_column(String(155))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Redaction-safe classified reason for a `failed` run (#605) — never raw adapter text (can carry
    # DSN/credential fragments).
    failure_reason: Mapped[str | None] = mapped_column(String(500))
    # Why a `queued` run is still queued (#1998) — `awaiting_worker_memory` when admission
    # control is holding it back, `starting` once a worker has it (#2638). NULL means waiting
    # on the broker; the lost-run reaper fails only those.
    queued_reason: Mapped[str | None] = mapped_column(String(64))
    # The outcome as it stood when the run finished (#2348): `results.check_id` is CASCADE, so
    # one derived from the remaining rows shrinks when a check is deleted. `recorded_results_total`
    # counts every row, skip and error included. Written when a run succeeds; NULL = not recorded
    # (in flight, failed or cancelled — those keep no results — or older than the backfill).
    recorded_results_total: Mapped[int | None] = mapped_column(Integer)
    recorded_checks_total: Mapped[int | None] = mapped_column(Integer)
    recorded_checks_passed: Mapped[int | None] = mapped_column(Integer)
    recorded_worst_severity: Mapped[str | None] = mapped_column(String(16))
    # When this run's results were added to `result_status_hourly` (#2010). NULL = not yet: a
    # reader counts such a run's results from `results` itself, so the rollup is never stale.
    results_rolled_up_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _created_at()


#: The ONE ordering key for a suite's checks and anything listed per check. `ordinal` is the
#: authoring order (#1334); the rest breaks ties and orders rows that have none.
CHECK_ORDER = (Check.ordinal.nulls_last(), Check.created_at.nulls_last(), Check.id)


class Result(Base):
    __tablename__ = "results"
    __table_args__ = (
        _in_check("status", RESULT_STATUSES, "status_valid"),
        Index("ix_results_run_id", "run_id"),
        Index("ix_results_check_id", "check_id"),
        # Retention-sweep partial indexes (#323), one per independently-swept column; each predicate
        # is TEXTUALLY identical to its sweep query's WHERE.
        Index(
            "ix_results_unpurged_created",
            "created_at",
            postgresql_where=text(
                "sample_failures_purged_at IS NULL AND sample_failures IS NOT NULL "
                "AND jsonb_typeof(sample_failures) <> 'null'"
            ),
        ),
        # Covers the `observed_value` sweep (#323 F1) — its predicate shares no term with the index
        # above, so without this it fell back to seq scans per batch.
        Index(
            "ix_results_unpurged_observed",
            "created_at",
            postgresql_where=text("jsonb_typeof(observed_value -> 'observed_value') = 'array'"),
        ),
        # #1267: the third observed_value shape — a monitor's raw `unparsed_value` cell.
        Index(
            "ix_results_unpurged_unparsed",
            "created_at",
            postgresql_where=text("observed_value ? 'unparsed_value'"),
        ),
        # #2010: an hour's results by time, for the part-hours at a summary window's edges.
        Index("ix_results_created_at", "created_at"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("runs.id", ondelete="CASCADE"), nullable=False
    )
    # CASCADE (#540): without it a suite that had ever run 500'd on delete.
    check_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("checks.id", ondelete="CASCADE"), nullable=False
    )
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    # SQL-aggregatable scalar + per-check runtime (ADR 0012); metric_value is the trend-friendly
    # mirror of the JSONB observed_value, NULL when no scalar.
    metric_value: Mapped[Decimal | None] = mapped_column(Numeric)
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    # none_as_null on all three (#907): None means "absent" and must be SQL NULL.
    observed_value: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    expected_value: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    sample_failures: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    sample_failures_purged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # How much of the dataset the check saw (#595).
    sampling: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    created_at: Mapped[datetime] = _created_at()


class ResultStatusHourly(Base):
    """Result counts per suite, UTC hour and status, over runs that succeeded (#2010).

    A summary of `results`, never a second source: it equals
    ``SELECT suite, hour, status, count(*)`` over the results of the runs whose
    ``results_rolled_up_at`` is set. It is added to when a run succeeds and subtracted from
    when a check (and so its results) is deleted. ``n`` can reach 0; such a row means nothing.
    """

    __tablename__ = "result_status_hourly"
    __table_args__ = (
        _in_check("status", RESULT_STATUSES, "status_valid"),
        CheckConstraint("n >= 0", name="n_nonnegative"),
    )

    # CASCADE: the counts die with the suite, as its runs and results do.
    suite_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("suites.id", ondelete="CASCADE"), primary_key=True
    )
    #: `results.created_at` truncated to the hour in UTC.
    hour: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    status: Mapped[str] = mapped_column(String(16), primary_key=True)
    n: Mapped[int] = mapped_column(BigInteger, nullable=False)


class Share(Base):
    __tablename__ = "shares"
    __table_args__ = (
        _in_check("permission", PERMISSIONS, "permission_valid"),
        UniqueConstraint("suite_id", "user_id", name="uq_shares_suite_user"),
        Index("ix_shares_user_id", "user_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    suite_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("suites.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    permission: Mapped[str] = mapped_column(String(16), nullable=False)
    created_at: Mapped[datetime] = _created_at()

    # Default-lazy on purpose: the hot authz path (`effective_permission`) must not pay a users
    # join; `list_shares` selectinloads it.
    user: Mapped["User"] = relationship()


class Notification(Base):
    """One user's copy of an in-app alert: the run outcome the alerting layer
    published, or a schedule the dispatcher turned off (no run), fanned out to everyone
    who could see the suite at the time (owner, grantees, workspace admins). `read_at`
    is that user's own state. A run entry's body is built from the already-redacted
    ``RunReport`` and never carries an observed value or a sample row.
    """

    __tablename__ = "notifications"
    __table_args__ = (
        _in_check("severity", NOTIFICATION_SEVERITIES, "notification_severity_valid"),
        _in_check("kind", NOTIFICATION_KINDS, "notification_kind_valid"),
        # The feed read and the unread badge: both newest-first per user.
        Index("ix_notifications_user_created", "user_id", text("created_at DESC"), text("id DESC")),
        Index(
            "ix_notifications_user_unread",
            "user_id",
            text("created_at DESC"),
            text("id DESC"),
            postgresql_where=text("read_at IS NULL"),
        ),
        Index("ix_notifications_suite_id", "suite_id"),
        Index("ix_notifications_incident_id", "incident_id"),
        Index("ix_notifications_asset_id", "asset_id"),
        # The 6-hour fold's lookup: a user's latest downstream entry for an upstream asset.
        Index(
            "ix_notifications_owner_fold",
            "user_id",
            "kind",
            "asset_id",
            text("last_occurred_at DESC"),
        ),
        # One row per user per run: a re-published outcome (worker retry) is a no-op, not a
        # duplicate entry (INSERT … ON CONFLICT DO NOTHING targets this).
        Index(
            "uq_notifications_user_run",
            "user_id",
            "run_id",
            unique=True,
            postgresql_where=text("run_id IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    # The recipient's own feed state dies with the recipient (GDPR Art 17).
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    # Feed entries die with the suite, like its runs and results (#540 posture).
    suite_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("suites.id", ondelete="CASCADE"), nullable=False
    )
    # The anchors a deep link resolves to. SET NULL: the entry outlives the row it pointed at
    # and the API then withholds the link instead of serving a dead one.
    run_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("runs.id", ondelete="SET NULL")
    )
    incident_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("incidents.id", ondelete="SET NULL")
    )
    kind: Mapped[str] = mapped_column(String(24), nullable=False, server_default=text("'run'"))
    # The upstream asset a downstream-owner entry is about (the fold's key). Dies with the asset.
    asset_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("assets.id", ondelete="CASCADE")
    )
    # Incidents folded into this entry, and the latest one's time (downstream entries only).
    occurrences: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("1"))
    last_occurred_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    severity: Mapped[str] = mapped_column(String(16), nullable=False)
    title: Mapped[str] = mapped_column(String(256), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    deep_link: Mapped[str] = mapped_column(String(512), nullable=False)
    created_at: Mapped[datetime] = _created_at()
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PipelineRun(Base):
    __tablename__ = "pipeline_runs"
    __table_args__ = (
        _in_check("provider", ORCHESTRATION_PROVIDERS, "provider_valid"),
        _in_check("status", PIPELINE_RUN_STATUSES, "status_valid"),
        UniqueConstraint("provider", "provider_run_id", name="uq_pipeline_runs_provider_run"),
        Index("ix_pipeline_runs_provider_pipeline", "provider", "pipeline_or_dag_id"),
        Index("ix_pipeline_runs_connection_id", "connection_id"),
        # #1814: the `runs.triggered_by` marker reconstructed from the stored columns, so
        # `orchestration.markers` can look a marker up (and detect a collision) without a
        # sequential scan. The expression must stay TEXTUALLY what `markers._reconstructed_marker`
        # emits, or the planner will not match it.
        Index(
            "ix_pipeline_runs_marker",
            text("(provider || ':' || pipeline_or_dag_id || ':' || provider_run_id)"),
        ),
        # #1245: the `/pipeline_runs` newest-first page order (`pipeline_run_order_by`).
        Index("ix_pipeline_runs_created_id", text("created_at DESC"), text("id DESC")),
        # The late-artifact retry sweep over runs still waiting on test results (ADR 0057).
        Index(
            "ix_pipeline_runs_test_results_pending",
            "test_results_pending_since",
            postgresql_where=text("test_results_pending_since IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    provider: Mapped[str] = mapped_column(String(16), nullable=False)
    # CASCADE (#753): observation rows are meaningless once their polling connection is gone; the
    # bare FK 500'd on delete (migration a3b4c5d6e7f8).
    connection_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("connections.id", ondelete="CASCADE"), nullable=False
    )
    provider_run_id: Mapped[str] = mapped_column(String(PIPELINE_RUN_ID_MAX_LENGTH), nullable=False)
    pipeline_or_dag_id: Mapped[str] = mapped_column(
        String(PIPELINE_RUN_ID_MAX_LENGTH), nullable=False
    )
    env: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    failure_reason: Mapped[str | None] = mapped_column(String(PIPELINE_FAILURE_REASON_MAX_LENGTH))
    last_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _created_at()
    #: Set while a finished run's test artifacts have not arrived; the retry gives up 24 hours
    #: after it (ADR 0057 §1). NULL otherwise.
    test_results_pending_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    #: What the test-results import did for this run: counts imported and not imported, by reason.
    test_results_import: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))


class TriggerBinding(Base):
    __tablename__ = "trigger_bindings"
    __table_args__ = (
        _in_check("provider", TRIGGER_PROVIDERS, "provider_valid"),
        _in_check("env", ENVS, "env_valid"),
        UniqueConstraint(
            "provider",
            "pipeline_or_dag_id",
            "env",
            "suite_id",
            name="uq_trigger_bindings_lookup",
        ),
        Index(
            "ix_trigger_bindings_provider_pipeline_env",
            "provider",
            "pipeline_or_dag_id",
            "env",
        ),
        Index("ix_trigger_bindings_suite_id", "suite_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    provider: Mapped[str] = mapped_column(String(16), nullable=False)
    pipeline_or_dag_id: Mapped[str] = mapped_column(String(256), nullable=False)
    env: Mapped[str] = mapped_column(String(16), nullable=False)
    suite_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("suites.id", ondelete="CASCADE"), nullable=False
    )
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()


#: Why a schedule's due tick started nothing: the suite had a run queued or running, its run
#: target does not resolve, or DataQ never runs it (imported results, ADR 0057).
SCHEDULE_SKIP_REASONS = ("run_in_flight", "invalid_target", "imported_suite")


class Schedule(Base):
    """A cron schedule that fires a suite run (A7). The beat dispatcher scans
    `enabled AND next_run_at <= now()` (indexed; cron parsed only on fire).
    NO-BACKFILL: a fire advances `next_run_at` to the next FUTURE occurrence, so a
    downtime gap fires at most once. `cron` is evaluated in `timezone` (DST-aware).
    """

    __tablename__ = "schedules"
    __table_args__ = (
        _in_check("last_skip_reason", SCHEDULE_SKIP_REASONS, "last_skip_reason_valid"),
        Index("ix_schedules_suite_id", "suite_id"),
        # The dispatcher's hot path.
        Index("ix_schedules_enabled_next_run_at", "enabled", "next_run_at"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    suite_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("suites.id", ondelete="CASCADE"), nullable=False
    )
    cron: Mapped[str] = mapped_column(String(128), nullable=False)
    # IANA tz name the cron is evaluated in.
    timezone: Mapped[str] = mapped_column(String(64), nullable=False, server_default=text("'UTC'"))
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    # Precomputed next fire (UTC); the dispatcher never parses cron on the scan.
    next_run_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    #: The last tick that started a run; a skipped tick leaves it alone.
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    #: The last tick that was due and started nothing. Kept when a later tick fires.
    last_skipped_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_skip_reason: Mapped[str | None] = mapped_column(String(32))
    #: Provenance, not lifecycle ownership — SET NULL; RESTRICT would make a user un-erasable (GDPR
    #: Art 17, #432/#1319).
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()


class SuiteNotification(Base):
    """Per-suite alert delivery config (one row per suite): whether (`enabled`), at
    what threshold (`alert_on`), and where — per-channel overrides falling back to
    the workspace config when NULL. Suites with no row use the default policy
    (alert on warn+). Cascade-deleted with the suite.
    """

    __tablename__ = "suite_notifications"
    __table_args__ = (
        _in_check("alert_on", ALERT_ON_POLICIES, "alert_on_valid"),
        UniqueConstraint("suite_id", name="uq_suite_notifications_suite_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    suite_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("suites.id", ondelete="CASCADE"), nullable=False
    )
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    # Default 'warn' matches the no-config fallback so saving a config doesn't silently change the
    # threshold.
    alert_on: Mapped[str] = mapped_column(String(16), nullable=False, server_default=text("'warn'"))
    # Per-suite Teams webhook — URL is token-bearing, so only the SecretStore ref is stored (NULL →
    # workspace webhook).
    webhook_secret_ref: Mapped[str | None] = mapped_column(String(256))
    # Per-suite Slack webhook ref, same shape (#633).
    slack_webhook_secret_ref: Mapped[str | None] = mapped_column(String(256))
    # Comma-separated addresses — not a secret, stored inline (NULL → EMAIL_TO, #633).
    email_recipients: Mapped[str | None] = mapped_column(String(1024))
    # Auto-resolve an active incident on first passing result (ADR 0034, #761); no row means the
    # default (on) — `incident_service.auto_resolve_enabled`.
    auto_resolve_incidents: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("true")
    )
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()


class NotificationChannel(Base):
    """A reusable alert destination (#1514): define a Teams/Slack/email channel once,
    reference it from many suites via `SuiteNotificationChannel`. Deliberately holds
    no routing policy of its own — `alert_on`/severity/enabled stay on
    `SuiteNotification`, so a channel is only ever a destination.
    """

    __tablename__ = "notification_channels"
    __table_args__ = (
        _in_check("type", NOTIFICATION_CHANNEL_TYPES, "notification_channel_type_valid"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    type: Mapped[str] = mapped_column(String(16), nullable=False)
    # Teams/Slack — URL is token-bearing, so only the SecretStore ref is stored.
    webhook_secret_ref: Mapped[str | None] = mapped_column(String(256))
    # Email — comma-separated addresses, not a secret, stored inline.
    email_recipients: Mapped[str | None] = mapped_column(String(1024))
    # Generic webhook (#1662): the destination URL is NOT the credential here (the HMAC
    # signature is), so it is stored in plaintext for admin visibility/audit — unlike
    # webhook_secret_ref above, where knowing the Teams/Slack URL alone is enough to post.
    webhook_url: Mapped[str | None] = mapped_column(String(2048))
    # The HMAC-SHA256 signing key DataQ generated for this channel (secrets.token_urlsafe),
    # stored via the SecretStore like every other channel credential — never accepted from
    # the caller, only shown once (at mint/rotate) in the API response, never again.
    hmac_secret_ref: Mapped[str | None] = mapped_column(String(256))
    # Generic webhook only (#1663): a user-authored template reshaping the generic
    # payload for a specific receiver (PagerDuty/Opsgenie/ServiceNow/Jira). Not a
    # secret — safe to read back for the admin UI to edit. `None` = the unmodified
    # generic payload (pre-#1663 behavior, unchanged).
    payload_template: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    # An optional extra auth header some receivers need beside the HMAC signature
    # (e.g. ServiceNow Basic/Bearer auth). The header NAME is not a secret; the
    # VALUE is — same webhook_secret_ref-style SecretStore pointer.
    auth_header_name: Mapped[str | None] = mapped_column(String(128))
    auth_header_secret_ref: Mapped[str | None] = mapped_column(String(256))
    # Provenance, not lifecycle ownership — SET NULL; RESTRICT would make a user
    # un-erasable (GDPR Art 17, #432/#1319), same rationale as every other created_by here.
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()


class SuiteNotificationChannel(Base):
    """A suite's reference to a reusable channel (#1514) — the many-to-many join.
    Deleting the suite unlinks it silently (cascade). Deleting the channel is
    application-gated on having no links left (mirrors `Connection` delete guard 1);
    `channel_id` is RESTRICT as the DB-level backstop for that guard, same pairing
    as the comparison-source FK on `Check` (ADR 0015).
    """

    __tablename__ = "suite_notification_channels"
    __table_args__ = (
        # The dependent-suites lookup on channel delete/rotate scans by channel_id.
        Index("ix_suite_notification_channels_channel_id", "channel_id"),
    )

    suite_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("suites.id", ondelete="CASCADE"), primary_key=True
    )
    channel_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("notification_channels.id", ondelete="RESTRICT"),
        primary_key=True,
    )
    created_at: Mapped[datetime] = _created_at()


class ChannelDelivery(Base):
    """The last delivery outcome of one alert destination for one suite (#2639): one row
    per (suite, channel type, destination), overwritten on every attempt. A destination is
    a linked channel (`channel_id`) or the suite's own destination of that type, its
    per-suite override or else the workspace default (`channel_id` NULL,
    `destination_key` 'suite'). `reason` is a code from a closed vocabulary
    (`alerting.delivery.DeliveryReason`), never exception text: webhook URLs are secrets.
    """

    __tablename__ = "channel_deliveries"
    __table_args__ = (
        _in_check("outcome", DELIVERY_OUTCOMES, "channel_delivery_outcome_valid"),
        _in_check("channel_type", NOTIFICATION_CHANNEL_TYPES, "channel_delivery_type_valid"),
        UniqueConstraint(
            "suite_id",
            "channel_type",
            "destination_key",
            name="uq_channel_deliveries_destination",
        ),
        Index("ix_channel_deliveries_channel_id", "channel_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    suite_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("suites.id", ondelete="CASCADE"), nullable=False
    )
    channel_type: Mapped[str] = mapped_column(String(16), nullable=False)
    channel_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("notification_channels.id", ondelete="CASCADE")
    )
    destination_key: Mapped[str] = mapped_column(String(36), nullable=False)
    run_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("runs.id", ondelete="SET NULL")
    )
    outcome: Mapped[str] = mapped_column(String(16), nullable=False)
    reason: Mapped[str | None] = mapped_column(String(32))
    http_status: Mapped[int | None] = mapped_column(SmallInteger)
    attempted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # The last time this destination accepted an alert for the suite; NULL = never.
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AssetColumnClassification(Base):
    """One persisted column classification from a source below the warehouse-tag floor
    (ADR 0049): today the profiler's email / encoded value detectors. Additive only — the
    verdict is always `sensitive`, so a row can add masking and never clear a column, and it
    never satisfies fail-closed clearance. `evidence` holds the detector's counts, never a
    value. A row is cleared by a workspace Admin (`dismissed_at`), not by a re-profile that
    happens not to see the values again; a dismissal survives re-detection, which keeps
    moving `last_detected_at`.
    """

    __tablename__ = "asset_column_classifications"
    __table_args__ = (
        _in_check("source", CLASSIFICATION_SOURCES, "source_valid"),
        _in_check("verdict", CLASSIFICATION_VERDICTS, "verdict_valid"),
        _in_check("detector", CLASSIFICATION_DETECTORS, "detector_valid"),
        CheckConstraint("jsonb_typeof(evidence) = 'object'", name="evidence_is_object"),
        CheckConstraint("last_detected_at >= first_detected_at", name="detected_order"),
        # One row per (asset, source, column), case-folded like the tags map's keys.
        Index(
            "uq_asset_column_classifications_cell",
            "asset_id",
            "source",
            text("lower(column_name)"),
            unique=True,
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    asset_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("assets.id", ondelete="CASCADE"), nullable=False
    )
    column_name: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    verdict: Mapped[str] = mapped_column(String(16), nullable=False)
    detector: Mapped[str] = mapped_column(String(32), nullable=False)
    evidence: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    first_detected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_detected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    dismissed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    dismissed_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = _created_at()


class LineageEdge(Base):
    """A directed upstream→downstream edge (ADR 0034) — a refreshed CACHE of external truth, keyed
    by provenance (no cross-source/cross-project merge); stale edges are pruned per source.
    """

    __tablename__ = "lineage_edges"
    __table_args__ = (
        UniqueConstraint(
            "upstream_asset_id",
            "downstream_asset_id",
            "source",
            "connection_id",
            name="uq_lineage_edges_up_down_source_conn",
        ),
        # Dedup key for connection-less sources (#762) — see migration 1a2b3c4d5e6f.
        Index(
            "uq_lineage_edges_up_down_source_nullconn",
            "upstream_asset_id",
            "downstream_asset_id",
            "source",
            unique=True,
            postgresql_where=text("connection_id IS NULL"),
        ),
        Index("ix_lineage_edges_upstream", "upstream_asset_id"),
        Index("ix_lineage_edges_downstream", "downstream_asset_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    upstream_asset_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("assets.id", ondelete="CASCADE"), nullable=False
    )
    downstream_asset_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("assets.id", ondelete="CASCADE"), nullable=False
    )
    # No CHECK — sources grow.
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    # Provenance + prune scope (CASCADE); NULL for connection-less sources, which dedupe via the
    # partial unique index above.
    connection_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("connections.id", ondelete="CASCADE")
    )
    first_seen: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    last_seen: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    # Column-level pairs (#901), union-merged on refresh (incremental sources only re-observe pairs
    # inside their window — never prune).
    columns: Mapped[list[Any] | None] = mapped_column(JSONB(none_as_null=True))
    # #1710: whether a pull ever LOOKED at this edge's column grain (`ColumnGrain`), so an edge
    # without pairs can say why. Per edge, not per connection: an incremental source only reads
    # column lineage for the window an edge was seen in. NULL = never recorded → "unknown".
    column_grain: Mapped[str | None] = mapped_column(String(32))


class Incident(Base):
    """A stateful, deduped, evidence-carrying incident (ADR 0034 decision 4, #761), anchored to
    (asset_id, check_id); repeat failures attach as occurrences. Dedup guarantee: at most one
    ACTIVE incident per pair, enforced by the partial unique index the engine's INSERT … ON
    CONFLICT DO NOTHING targets (#420 discipline).
    """

    __tablename__ = "incidents"
    __table_args__ = (
        _in_check("status", INCIDENT_STATUSES, "incident_status_valid"),
        _in_check("resolution", INCIDENT_RESOLUTIONS, "incident_resolution_valid"),
        # Single-sourced from INCIDENT_RESOLVED_BY so vocabulary and constraint can't drift.
        CheckConstraint(
            "resolved_by IS NULL OR resolved_by IN ("
            + ", ".join(f"'{v}'" for v in INCIDENT_RESOLVED_BY)
            + ")",
            name="incident_resolved_by_valid",
        ),
        Index("ix_incidents_asset_id", "asset_id"),
        Index("ix_incidents_check_id", "check_id"),
        Index("ix_incidents_suite_id", "suite_id"),
        Index("ix_incidents_status", "status"),
        # #1245: the `/incidents` page order — `last_seen_at`, not `created_at`, because the
        # list orders, filters and windows on the most recent breach (`list_incidents`).
        Index("ix_incidents_last_seen_id", text("last_seen_at DESC"), text("id DESC")),
        # The "assigned to" filter (ADR 0056), in page order. Partial on IS NOT NULL only, which a
        # bound `assignee_user_id = $1` implies, so a generic plan reaches it under any driver.
        Index(
            "ix_incidents_assignee",
            "assignee_user_id",
            text("last_seen_at DESC"),
            text("id DESC"),
            postgresql_where=text("assignee_user_id IS NOT NULL"),
        ),
        Index("ix_incidents_assigned_by", "assigned_by"),
        # The dedup guarantee; the engine's ON CONFLICT index_where mirrors this predicate — keep
        # the two in sync.
        Index(
            "uq_incidents_active_asset_check",
            "asset_id",
            "check_id",
            unique=True,
            postgresql_where=text(
                "status IN (" + ", ".join(f"'{s}'" for s in INCIDENT_ACTIVE_STATUSES) + ")"
            ),
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    asset_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("assets.id", ondelete="CASCADE"), nullable=False
    )
    check_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("checks.id", ondelete="CASCADE"), nullable=False
    )
    suite_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("suites.id", ondelete="CASCADE"), nullable=False
    )
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default=text("'open'"))
    # 'user' | 'auto'; NULL until resolved.
    resolved_by: Mapped[str | None] = mapped_column(String(16))
    resolution: Mapped[str | None] = mapped_column(String(32))
    occurrence_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("1"))
    # Latest failing occurrence; open time = created_at.
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    acknowledged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    acknowledged_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    acknowledge_note: Mapped[str | None] = mapped_column(Text)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # How many people owner routing left out when the incident opened (ADR 0056 §5): the
    # downstream-asset and recipient caps. NULL = not routed; 0 = nobody was left out.
    owner_notifications_sent: Mapped[int | None] = mapped_column(Integer)
    owner_notifications_capped: Mapped[int | None] = mapped_column(Integer)
    resolved_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    resolution_note: Mapped[str | None] = mapped_column(Text)
    # One accountable person (ADR 0056); kept through resolve. SET NULL when the user is deleted.
    assignee_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    assigned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    assigned_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    # Reopen chain; SET NULL so pruning an old incident never orphans its successor.
    prior_incident_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("incidents.id", ondelete="SET NULL")
    )
    # Deterministic evidence card snapshot; never sample_failures content.
    evidence: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()


class WorkspaceHealth(Base):
    """Workspace-level delivered-alert flags (#1052), one row per signal key — the #843 delivered-
    first discipline for signals with no Connection row.
    """

    __tablename__ = "workspace_health"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    alerted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    #: Structured signal detail (#1886) — `None` for signals that carry nothing beyond
    #: the key/timestamp (poll-staleness flag, near-miss markers, beat heartbeat).
    payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    updated_at: Mapped[datetime] = _updated_at()


# ── Audit events (ADR 0041 phase 1, #1318) ───────────────────────────────────── Discriminator on
# `audit_events.action_class`. `config` = a principal changed configuration (phase 1).
AUDIT_ACTION_CLASSES = ("config", "access")

#: Deliberately NO `system` value (ADR 0041 §2.1): machine writes are out of scope, and a `system`
#: actor would invite smuggling them in.
AUDIT_ACTOR_KINDS = ("user", "pat", "webhook")


class AuditEvent(Base):
    """Append-only record of a deliberate act by a principal (ADR 0041) — the record the cascading
    Type-4 snapshot tables structurally cannot keep (the delete). `entity_id` carries NO FK
    deliberately: CASCADE loses the record, RESTRICT blocks deletion.
    """

    __tablename__ = "audit_events"
    __table_args__ = (
        _in_check("action_class", AUDIT_ACTION_CLASSES, "action_class_valid"),
        _in_check("actor_kind", AUDIT_ACTOR_KINDS, "actor_kind_valid"),
        # Entity-history read; `entity_type` leads the key.
        Index(
            "ix_audit_events_entity",
            "entity_type",
            "entity_id",
            text("occurred_at DESC"),
        ),
        # Workspace feed; `action_class` leads so a class-scoped sweep never scans the other class
        # (phase-2 volume dwarfs phase 1's).
        Index(
            "ix_audit_events_class_occurred",
            "action_class",
            text("occurred_at DESC"),
        ),
        # "What did this principal do", newest first.
        Index(
            "ix_audit_events_actor",
            "actor_user_id",
            text("occurred_at DESC"),
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    occurred_at: Mapped[datetime] = _created_at()
    action_class: Mapped[str] = mapped_column(String(16), nullable=False)
    #: Dotted `entity.verb`.
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    entity_type: Mapped[str] = mapped_column(String(32), nullable=False)
    #: NO foreign key — see the class docstring. Nullable for acts with no single row.
    entity_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    #: SET NULL: the event must outlive its actor; `actor_label` keeps it legible.
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    actor_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    #: Denormalized identity as at action time.
    actor_label: Mapped[str | None] = mapped_column(String(320))
    before: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    after: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    #: Correlates with the log line and OTel span carrying the same request id (#525).
    request_id: Mapped[str | None] = mapped_column(String(64))
    #: Hash chain (ADR 0041 §9 / #1460). Nullable and NOT backfilled — a row written
    #: before the chain shipped has no `row_hash` and is reported as unverifiable
    #: legacy, never silently treated as a break. See `audit_chain.py`.
    prev_hash: Mapped[str | None] = mapped_column(String(64))
    row_hash: Mapped[str | None] = mapped_column(String(64))
    #: When a payload path was scrubbed (ADR 0041 §9, 2026-11-08 amendment). Display only and
    #: outside the row hash: verification trusts the chained scrub event, never this column.
    scrubbed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    actor: Mapped["User | None"] = relationship()

    @property
    def actor_display(self) -> str | None:
        """Live user label if the row survives, else the write-time snapshot."""
        if self.actor is not None:
            return self.actor.display_name or self.actor.email
        return self.actor_label


class AuditChainState(Base):
    """Singleton row tracking the audit hash chain's current head (#1460).

    Locked via `with_for_update=True` (see `connection_lock.py`'s idiom) so
    concurrent writers serialize on one well-known row rather than racing to read
    "the latest `audit_events` row" — which also gives O(1) head lookup regardless
    of table size or a purge having just run.
    """

    __tablename__ = "audit_chain_state"
    __table_args__ = (CheckConstraint("id = 1", name="singleton"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    head_hash: Mapped[str | None] = mapped_column(String(64))
    #: NO foreign key — same reasoning as `AuditEvent.entity_id`.
    head_event_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    updated_at: Mapped[datetime] = _updated_at()


class PrivacySetting(Base):
    """The workspace's zero-sample privacy switch (#1887). One row, the
    `AuditChainState` idiom.

    `PRIVACY_ZERO_SAMPLE_MODE` stays the fail-safe floor: the effective value is
    the env OR this row, resolved by `privacy_settings_service.zero_sample_mode`,
    so an env `true` can never be turned off from the UI.
    """

    __tablename__ = "privacy_settings"
    __table_args__ = (CheckConstraint("id = 1", name="singleton"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    zero_sample_mode: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    #: SET NULL: the setting outlives the admin who changed it (the #1319 rule).
    updated_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    updated_at: Mapped[datetime] = _updated_at()


class ScoringSetting(Base):
    """The workspace's health-score penalty weights (#1559). One row, the
    `AuditChainState` idiom; an absent row means the ADR 0005 defaults.

    Scores are computed live on read (never stored), so a change here recolours
    every score everywhere at once — the recorded decision in ADR 0005's 2026-09
    amendment. The audit event is the only trace of the step.
    """

    __tablename__ = "scoring_settings"
    __table_args__ = (
        CheckConstraint(
            "warn_weight >= 0 AND warn_weight <= fail_weight "
            "AND fail_weight <= critical_weight AND critical_weight > 0",
            name="weights_ordered",
        ),
        CheckConstraint("id = 1", name="singleton"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    warn_weight: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=False)
    fail_weight: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=False)
    critical_weight: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=False)
    updated_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    updated_at: Mapped[datetime] = _updated_at()


class CoverageSetting(Base):
    """The workspace's sensitivity for automatic baselines (ADR 0047, 2026-10-13 amendment).
    One row, the `ScoringSetting` idiom; an absent row means the built-in defaults.

    `config` holds the same document as `assets.auto_coverage_config`, which overrides it
    per table.
    """

    __tablename__ = "coverage_settings"
    __table_args__ = (
        CheckConstraint("id = 1", name="singleton"),
        CheckConstraint("jsonb_typeof(config) = 'object'", name="config_is_object"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    config: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    updated_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    updated_at: Mapped[datetime] = _updated_at()


class TelemetrySetting(Base):
    """The workspace's usage-telemetry opt-in (#1707). One row, the `CoverageSetting` idiom;
    an absent row means off."""

    __tablename__ = "telemetry_settings"
    __table_args__ = (CheckConstraint("id = 1", name="singleton"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    updated_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    updated_at: Mapped[datetime] = _updated_at()


class SeasonalPeriod(Base):
    """One entry of the workspace calendar of declared seasonal periods (ADR 0048 decision 5).

    `recurring` is a month-and-day range every year (it may wrap the year end); `dated` is an
    explicit start and end. Dated entries sharing a `series` are occurrences of one period
    across years. A check attaches entries by id in its config; nothing applies by default.
    """

    __tablename__ = "seasonal_periods"
    __table_args__ = (
        _in_check("kind", SEASONAL_PERIOD_KINDS, "kind_valid"),
        CheckConstraint(
            "(kind = 'recurring' AND start_month BETWEEN 1 AND 12 AND start_day BETWEEN 1 AND 31 "
            "AND end_month BETWEEN 1 AND 12 AND end_day BETWEEN 1 AND 31 "
            "AND start_day <= (CASE start_month WHEN 2 THEN 29 WHEN 4 THEN 30 WHEN 6 THEN 30 "
            "WHEN 9 THEN 30 WHEN 11 THEN 30 ELSE 31 END) "
            "AND end_day <= (CASE end_month WHEN 2 THEN 29 WHEN 4 THEN 30 WHEN 6 THEN 30 "
            "WHEN 9 THEN 30 WHEN 11 THEN 30 ELSE 31 END) "
            "AND start_month IS NOT NULL AND start_day IS NOT NULL "
            "AND end_month IS NOT NULL AND end_day IS NOT NULL "
            "AND start_date IS NULL AND end_date IS NULL AND series IS NULL) "
            "OR (kind = 'dated' AND start_date IS NOT NULL AND end_date IS NOT NULL "
            "AND end_date >= start_date "
            "AND start_month IS NULL AND start_day IS NULL AND end_month IS NULL "
            "AND end_day IS NULL)",
            name="shape",
        ),
        CheckConstraint(
            "name = btrim(name) AND name <> '' "
            "AND (series IS NULL OR (series = btrim(series) AND series <> ''))",
            name="trimmed",
        ),
        Index("uq_seasonal_periods_name_lower", text("lower(name)"), unique=True),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    start_month: Mapped[int | None] = mapped_column(SmallInteger)
    start_day: Mapped[int | None] = mapped_column(SmallInteger)
    end_month: Mapped[int | None] = mapped_column(SmallInteger)
    end_day: Mapped[int | None] = mapped_column(SmallInteger)
    start_date: Mapped[date | None] = mapped_column(Date)
    end_date: Mapped[date | None] = mapped_column(Date)
    series: Mapped[str | None] = mapped_column(String(128))
    note: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    updated_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()


class AuditChainCheckpoint(Base):
    """One row per retention-sweep purge (#1460) — the documented explanation for
    the chain discontinuity a purge necessarily creates at its tail. Verification
    treats a surviving row's `prev_hash` as legitimate if it matches either a live
    prior row OR a checkpoint's `last_deleted_row_hash`; anything else is a break.
    """

    __tablename__ = "audit_chain_checkpoints"

    id: Mapped[uuid.UUID] = _uuid_pk()
    created_at: Mapped[datetime] = _created_at()
    #: The retention cutoff this purge ran against.
    cutoff: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    deleted_count: Mapped[int] = mapped_column(Integer, nullable=False)
    #: NO foreign key — the row this points to is, by definition, about to be deleted.
    last_deleted_event_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    last_deleted_row_hash: Mapped[str | None] = mapped_column(String(64))
    #: The surviving row whose `prev_hash` the purge cut. NULL if none is chained onto a deleted
    #: row: nothing survived, or only rows from before the chain were deleted.
    first_surviving_event_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    #: Whether the external anchor publish succeeded for this checkpoint — a failed
    #: publish never blocks the purge (ADR 0041 §2.6.3's precedent for phase-2 reads),
    #: but must not be reported as if it happened.
    anchored: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)


# ── Outbound-LLM seam (ADR 0042, #1511) ──────────────────────────────────────
LLM_PROVIDERS = ("anthropic", "openai_compatible", "snowflake_cortex")
LLM_STRUCTURED_OUTPUT_MODES = ("native", "prompt_json")
LLM_INVOCATION_KINDS = ("ping", "sql_generation", "check_suggestion", "rca_narrative")
LLM_INVOCATION_STATUSES = ("pending", "running", "succeeded", "failed")
# The in-flight subset the #1644 reaper sweeps; `ix_llm_invocations_status_open` covers it.
LLM_INVOCATION_OPEN_STATUSES = ("pending", "running")


class LlmSetting(Base):
    """The workspace's single outbound-LLM provider config (ADR 0042). One row;
    no row (or `enabled=false`) means every LLM feature is absent. The API key
    is NEVER stored here — only the SecretStore ref.
    """

    __tablename__ = "llm_settings"
    __table_args__ = (
        _in_check("provider", LLM_PROVIDERS, "llm_provider_valid"),
        _in_check("structured_output", LLM_STRUCTURED_OUTPUT_MODES, "llm_structured_output_valid"),
        CheckConstraint("id = 1", name="singleton"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    #: Required for `openai_compatible`; optional first-party override for `anthropic`.
    base_url: Mapped[str | None] = mapped_column(String(512))
    model: Mapped[str] = mapped_column(String(128), nullable=False)
    #: NULL = credential-less endpoint (a local server) — allowed for `openai_compatible` only.
    api_key_secret_ref: Mapped[str | None] = mapped_column(String(256))
    #: `snowflake_cortex` only: the Snowflake connection whose credential runs `CORTEX.COMPLETE`.
    #: SET NULL on delete — the provider then reports its credential missing.
    connection_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("connections.id", ondelete="SET NULL")
    )
    structured_output: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=text("'native'")
    )
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()


class LlmInvocation(Base):
    """One outbound LLM round-trip (ADR 0042): the polling target for the UI AND
    the audit/cost record the G4 posture disclosure rests on. Prompts carry the
    schema and masked profile statistics — including the most frequent values of
    columns not classified as sensitive — and never sample rows. Retention (#2824):
    `llm_retention` clears the content, then deletes the row after the audit window.
    """

    __tablename__ = "llm_invocations"
    __table_args__ = (
        _in_check("kind", LLM_INVOCATION_KINDS, "llm_invocation_kind_valid"),
        _in_check("status", LLM_INVOCATION_STATUSES, "llm_invocation_status_valid"),
        Index("ix_llm_invocations_requested_by", "requested_by_user_id"),
        # #1717: the #1644 reaper's per-status equality sweeps. Partial, so it stays a few rows wide
        # while the table (kept for the audit window, G4 audit record) grows.
        Index(
            "ix_llm_invocations_status_open",
            "status",
            postgresql_where=text(
                "status IN (" + ", ".join(f"'{s}'" for s in LLM_INVOCATION_OPEN_STATUSES) + ")"
            ),
        ),
        # #1743: `llm_rca.latest_narrative_invocation`, called per active incident from the
        # alert-dispatch path. The expression must stay TEXTUALLY what the ORM emits for
        # `LlmInvocation.request["incident_id"].astext`, or the planner will not match it.
        Index(
            "ix_llm_invocations_rca_incident",
            text("(request ->> 'incident_id')"),
            text("created_at DESC"),
            text("id DESC"),
            postgresql_where=text("kind = 'rca_narrative' AND status = 'succeeded'"),
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=text("'pending'")
    )
    #: SET NULL: the record outlives its requester (G2 erasure, the #1319 rule).
    requested_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL")
    )
    #: SET NULL, not CASCADE: this is the cost/audit record — it outlives the suite
    #: it was scoped to, exactly as it outlives its requester.
    suite_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("suites.id", ondelete="SET NULL")
    )
    #: What the caller asked for (kind-shaped, pre-prompt); never warehouse values.
    request: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    #: sha256 of the assembled prompt — proves WHAT context shape left, without storing it twice.
    context_fingerprint: Mapped[str | None] = mapped_column(String(64))
    response: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    error: Mapped[str | None] = mapped_column(String(1024))
    input_tokens: Mapped[int | None] = mapped_column(Integer)
    output_tokens: Mapped[int | None] = mapped_column(Integer)
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = _created_at()
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


__all__ = [
    "CONTRACT_CHECK_ORIGIN",
    "Asset",
    "AuditChainCheckpoint",
    "AuditChainState",
    "AuditEvent",
    "Base",
    "Check",
    "Connection",
    "Contract",
    "Incident",
    "LineageEdge",
    "LlmInvocation",
    "LlmSetting",
    "PipelineRun",
    "Result",
    "ResultStatusHourly",
    "Run",
    "Schedule",
    "Share",
    "Suite",
    "SuiteNotification",
    "TriggerBinding",
    "User",
    "WorkspaceHealth",
    "WorkspaceMember",
]
