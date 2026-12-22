# DataQ — System Architecture

> Keep these diagrams in sync with the code. A new component, datasource, integration or
> table updates the matching diagram in the same change; a test fails when the ER diagram
> and the models disagree.
>
> The diagrams use Azure component names (Container Apps, Key Vault, App Insights, Azure AD).
> Read them as "the secret store", "the observability backend" and "the OIDC authority": AWS
> (Secrets Manager, CloudWatch and X-Ray, Cognito) and Kubernetes sit behind the same seams.
> See [Azure and AWS compared](../operate/deployment.md#azure-and-aws-compared).

```mermaid
%%{init: {'flowchart': {'curve': 'linear'}}}%%
flowchart LR
    subgraph orch["⚙️ Orchestration — monitor + trigger only"]
        ADF["Azure Data Factory"]
        AF["Apache Airflow"]
        DBT["dbt"]
    end
    subgraph clients["🌐 Clients"]
        AICli["AI clients · Claude/Copilot/Cursor"]
        Web["Web UI · React SPA"]
    end
    subgraph platform["🟦 DataQ Platform · Azure Container Apps"]
        Frontend["Frontend · nginx + React SPA<br/>sole public ingress · runtime auth config"]
        API["FastAPI · internal ingress<br/>REST /api/v1 + /mcp"]
        Worker["Celery worker<br/>GX Core execution · queues celery + llm"]
        Beat["Celery beat · own process<br/>schedules only, never executes"]
        Infra["PostgreSQL · Redis · Key Vault · App Insights<br/>state · queue · secrets · traces"]
    end
    subgraph alerts["🔔 Alerts · ResultPublisher seam"]
        Teams["Teams · Slack"]
        Email["Email · SMTP"]
        Hook["Generic webhook"]
    end
    subgraph ds["📊 Datasources — checks execute here"]
        SF["Snowflake"]
        Files["ADLS Gen2 · S3 · GCS · flat files"]
        UC["Unity Catalog · Databricks"]
        Iceberg["Apache Iceberg · native pyiceberg read"]
        PGDS["PostgreSQL · MySQL / MariaDB · Trino · SQL Server · Athena · Redshift · BigQuery<br/>generic SQL base, pushdown"]
    end

    Web -->|HTTPS| Frontend
    AICli -->|MCP · HTTP| Frontend
    orch -->|"webhook / HMAC callback · gate request<br/>+ 10-min poll fallback"| Frontend
    Frontend -->|"same-origin proxy<br/>/api + /mcp + /healthz"| API
    API -->|enqueue run| Worker
    API -.-> Infra
    Worker -.-> Infra
    Beat -.->|schedule tick, enqueue| Infra
    Worker -->|run outcome| alerts
    Worker -->|checks| ds

    classDef hub fill:#E6F1FB,stroke:#185FA5,color:#0C449C
    classDef src fill:#E1F5EE,stroke:#0F6E56,color:#085041
    classDef integ fill:#FAEEDA,stroke:#854F0B,color:#633806
    classDef notify fill:#FAECE7,stroke:#993C1D,color:#712B13
    classDef client fill:#F1EFE8,stroke:#5F5E5A,color:#444441
    class API,Worker,Beat,Infra,Frontend hub
    class SF,Files,UC,Iceberg,PGDS src
    class ADF,AF,DBT integ
    class Teams,Email,Hook notify
    class Web,AICli client
    style platform fill:#F4F9FE,stroke:#185FA5
    style ds fill:#F0FBF7,stroke:#0F6E56
    style orch fill:#FDF7EC,stroke:#854F0B
    style alerts fill:#FDF3EF,stroke:#993C1D
    style clients fill:#F7F6F2,stroke:#5F5E5A
    linkStyle default stroke:#5B6B7B,stroke-width:1.5px
```

Inputs (clients, orchestrators) on the left drive the platform in the centre, which runs
checks against datasources and publishes outcomes to alert channels on the right.

## Legend

| Colour | Group |
|---|---|
| Grey | Clients: the web UI and AI clients over MCP |
| Orange | Orchestration: ADF, Airflow, dbt. Monitored and able to trigger runs; **never** datasources |
| Blue | The platform: frontend, API, worker, beat, and the backing services |
| Green | Datasources: checks run against these |
| Red | Alert channels (the `ResultPublisher` seam) |

## Data model (ER diagram)

> Source of truth: [`backend/app/db/models.py`](https://github.com/TheurgicDuke771/DataQ/blob/main/backend/app/db/models.py).
> Every table appears below; columns are the ones that explain the design, not the full list.

```mermaid
erDiagram
    users {
        uuid id PK
        string aad_object_id UK "nullable — NULL for email-code identities"
        string oidc_issuer "issuer that vouched for aad_object_id"
        string email UK "unique on lower(email) — the cross-authenticator identity key"
        string display_name
        bool display_name_override "user-set name survives IdP re-sync"
        string role "admin | member | viewer (ADR 0033)"
        timestamptz last_seen_at
    }
    workspace_members {
        uuid id PK
        string email UK "unique on lower(email) - who is admitted to the workspace"
        string initial_role "seeds the users row on first sign-in only (ADR 0043)"
        string source "admin | auto_import - auto_import rows await review"
        uuid invited_by FK "SET NULL - the membership outlives the inviter"
        timestamptz created_at
    }
    api_keys {
        uuid id PK
        uuid user_id FK "CASCADE"
        string name "label, e.g. ci-smoke"
        string key_prefix "dq_live_ + 4 — identifies without revealing"
        string key_hash UK "sha256 hex; plaintext never stored"
        timestamptz expires_at "mandatory, at most 365 days"
        timestamptz revoked_at
        timestamptz last_used_at "throttled"
    }
    sessions {
        uuid id PK
        uuid user_id FK "CASCADE"
        string token_hash UK "sha256 hex of the dq_sess_ cookie token"
        timestamptz expires_at "fixed horizon — no refresh"
        timestamptz revoked_at "logout"
    }
    otp_codes {
        uuid id PK
        string email "normalized; deliberately not FK'd to users"
        string code_hash "sha256 hex of the 6-digit code"
        timestamptz expires_at "10-minute TTL"
        timestamptz consumed_at "redeemed or superseded"
        int attempts "incremented before each compare; capped"
    }
    connections {
        uuid id PK
        string name "unique per env"
        string type "snowflake / adls_gen2 / s3 / gcs / unity_catalog / iceberg / postgres / mysql / trino / mssql / athena / redshift / bigquery / adf / airflow / dbt"
        string env "dev / qa / uat / prod"
        jsonb config "non-secret settings"
        string secret_ref "SecretStore key, never the credential"
        jsonb engine_capabilities "native engines this connection offers (ADR 0036)"
        uuid created_by FK "SET NULL"
        timestamptz last_polled_at "orchestrator poll health: + last_poll_error, consecutive_poll_failures, health_alerted_at"
        timestamptz last_auth_failure_at "datasource auth health: + last_auth_success_at, consecutive_auth_failures, last_auth_error"
        timestamptz credential_expires_at "+ credential_expiry_checked_at — NULL = unknown, never 'does not expire'"
        timestamptz lineage_last_refresh_at "lineage pull state (ADR 0034): + watermark, tier, degraded reason, last error"
        timestamptz inventory_sync_last_attempted_at "inventory sync state (ADR 0040): + last error, failing since, table count"
    }
    connection_versions {
        uuid id PK
        uuid connection_id FK "CASCADE"
        int version_no "per-connection sequence"
        string name
        string type
        string env
        jsonb config "never a credential"
        uuid changed_by FK "SET NULL"
        timestamptz redacted_at "config emptied by an admin"
        uuid redacted_by FK "SET NULL"
    }
    assets {
        uuid id PK
        string namespace "OpenLineage dataset namespace (ADR 0034)"
        string name "OpenLineage dataset name — (namespace,name) unique"
        string env "metadata, not identity"
        uuid connection_id FK "provenance hint (SET NULL)"
        uuid owner_user_id FK "SET NULL"
        string description "workspace-Admin-set"
        jsonb column_tags "warehouse classifications, cached"
        timestamptz column_tags_refreshed_at "'never looked' vs 'looked, found none'"
        timestamptz detected_classifications_refreshed_at "last full profile that fed the profiler source (ADR 0049)"
        bool auto_coverage_excluded "left out of automatic coverage (ADR 0047)"
        jsonb auto_coverage_config "per-table baseline sensitivity; NULL = workspace setting"
        timestamptz first_seen
        timestamptz last_seen
    }
    asset_column_classifications {
        uuid id PK
        uuid asset_id FK "CASCADE (ADR 0049)"
        string column_name "case-folded, unique per (asset, source)"
        string source "profiler"
        string verdict "always sensitive — never a clearance"
        string detector "email / encoded"
        jsonb evidence "detector counts, never a value"
        timestamptz first_detected_at
        timestamptz last_detected_at "keeps moving after a dismissal"
        timestamptz dismissed_at "cleared by a workspace Admin only"
        uuid dismissed_by FK "SET NULL on erasure"
        timestamptz created_at
    }
    lineage_edges {
        uuid id PK
        uuid upstream_asset_id FK "CASCADE (ADR 0034)"
        uuid downstream_asset_id FK "CASCADE"
        string source "lineage source, e.g. 'dbt'"
        uuid connection_id FK "CASCADE — the refreshing connection; (up,down,source,connection) unique"
        jsonb columns "column-level mapping when the source provides one"
        string column_grain "whether column detail was recorded"
        timestamptz first_seen
        timestamptz last_seen
    }
    suites {
        uuid id PK
        string name
        string description
        uuid connection_id FK "NO ACTION — a connection with suites cannot be deleted"
        uuid asset_id FK "resolved target asset (SET NULL)"
        jsonb target "table / path / UC name the checks run against"
        jsonb column_policy "failing-sample redaction policy"
        string origin "user / auto — auto = owned by the coverage loop (ADR 0047)"
        jsonb auto_state "coverage-loop bookkeeping"
        uuid contract_id FK "the data contract it enforces (ADR 0052; SET NULL)"
        string contract_object "the ODCS schema object"
        uuid created_by FK "SET NULL"
    }
    contracts {
        uuid id PK
        string odcs_id "the document's own id — identity with version (ADR 0052)"
        string version
        string name "display only"
        string status
        string api_version "the ODCS apiVersion declared"
        jsonb spec "the ODCS document, verbatim"
        jsonb unmapped "clauses no check enforces, with the reason"
        uuid created_by FK "SET NULL"
    }
    checks {
        uuid id PK
        uuid suite_id FK "CASCADE"
        string name
        string kind "expectation / freshness / volume / schema_drift / anomaly / comparison / aggregate / pii_drift (ADR 0012)"
        string expectation_type
        string origin "user / auto / suggestion / contract"
        jsonb contract_ref "the contract clause a contract-origin check enforces"
        string engine "gx / dmf / dqx / dataplex — default gx (ADR 0036)"
        string dimension "DQ dimension (ADR 0038); NULL = unclassified"
        uuid source_connection_id FK "comparison baseline (ADR 0015; RESTRICT)"
        int ordinal "display and run order"
        numeric warn_threshold
        numeric fail_threshold
        numeric critical_threshold
        jsonb config "expectation kwargs"
        timestamptz alert_snoozed_until
        bool enabled "false = kept with its history, left out of runs"
    }
    monitor_baselines {
        uuid id PK
        uuid check_id FK "CASCADE — UNIQUE, one current baseline"
        string kind "denormalized from check"
        jsonb baseline "schema snapshot / anomaly params"
        timestamptz captured_at
        uuid captured_by FK "SET NULL; NULL = run-captured"
    }
    check_suggestions {
        uuid id PK
        uuid suite_id FK "CASCADE (ADR 0047)"
        string source "profile / llm"
        string status "pending / accepted / rejected — (suite, fingerprint) unique, so a rejection is remembered"
        string fingerprint "sha256 of expectation type + canonical config"
        string expectation_type
        jsonb config
        string rationale
        uuid check_id FK "SET NULL — the check created on accept"
        uuid decided_by FK "SET NULL"
        timestamptz decided_at
    }
    check_versions {
        uuid id PK
        uuid check_id FK "CASCADE"
        int version_no "per-check sequence"
        string name
        string kind
        string engine
        string expectation_type
        string dimension
        uuid source_connection_id "snapshot — plain UUID, no FK"
        jsonb config
        numeric warn_threshold
        numeric fail_threshold
        numeric critical_threshold
        bool enabled
        uuid changed_by FK "SET NULL"
        timestamptz redacted_at "config emptied down to the tested column"
        uuid redacted_by FK "SET NULL"
    }
    audit_events {
        uuid id PK
        timestamptz occurred_at
        string action_class "config / access (ADR 0041)"
        string action "check.update / share.grant / run_results.read / …"
        string entity_type
        uuid entity_id "no FK — the audit row outlives the entity"
        uuid actor_user_id FK "SET NULL"
        string actor_kind "user / pat / webhook — no 'system'"
        string actor_label "denormalized, survives the SET NULL"
        jsonb before
        jsonb after
        string request_id
        string prev_hash "hash chain"
        string row_hash
        timestamptz scrubbed_at "set by an audited scrub only"
    }
    audit_chain_state {
        int id PK "singleton — always 1"
        string head_hash "locked FOR UPDATE at commit"
        uuid head_event_id "no FK"
        timestamptz updated_at
    }
    audit_chain_checkpoints {
        uuid id PK
        timestamptz created_at
        timestamptz cutoff "the retention cutoff this purge ran against"
        int deleted_count
        uuid last_deleted_event_id "no FK — about to be deleted"
        string last_deleted_row_hash
        uuid first_surviving_event_id "no FK; NULL if no surviving row is chained onto a deleted one"
        boolean anchored "whether the external anchor publish succeeded"
    }
    runs {
        uuid id PK
        uuid suite_id FK "CASCADE"
        uuid asset_id FK "stamped at dispatch (SET NULL)"
        string status "queued / running / succeeded / failed / cancelled"
        string triggered_by "manual:user / mcp:user / schedule:id / provider:pipeline:run_id / suite:suite_id:run_id"
        string celery_task_id
        string failure_reason "operational failure classification"
        string queued_reason "e.g. awaiting_worker_memory"
        int recorded_results_total "outcome at completion: + checks total, checks passed"
        string recorded_worst_severity "warn / fail / critical"
        timestamptz results_rolled_up_at "when its results joined result_status_hourly"
        timestamptz started_at
        timestamptz finished_at
    }
    result_status_hourly {
        uuid suite_id PK,FK "CASCADE"
        timestamptz hour PK "results.created_at truncated to the UTC hour"
        string status PK "pass warn fail critical + skip error"
        bigint n "a summary of results, never a second source"
    }
    results {
        uuid id PK
        uuid run_id FK "CASCADE"
        uuid check_id FK "CASCADE"
        string status "pass warn fail critical + skip error"
        numeric metric_value "SQL-aggregatable scalar (ADR 0012)"
        int duration_ms
        jsonb observed_value
        jsonb expected_value
        jsonb sample_failures "redacted failing rows, at most 20"
        timestamptz sample_failures_purged_at
        jsonb sampling "read strategy + counts — NULL = full read"
    }
    shares {
        uuid id PK
        uuid suite_id FK "CASCADE"
        uuid user_id FK "CASCADE"
        string permission "view / edit (admin is schema-legal, never granted)"
    }
    tags {
        uuid id PK
        string name "unique, lower-case label"
    }
    suite_tags {
        uuid suite_id PK,FK "CASCADE"
        uuid tag_id PK,FK "CASCADE"
    }
    asset_tags {
        uuid asset_id PK,FK "CASCADE"
        uuid tag_id PK,FK "CASCADE"
    }
    connection_tags {
        uuid connection_id PK,FK "CASCADE"
        uuid tag_id PK,FK "CASCADE"
    }
    check_tags {
        uuid check_id PK,FK "CASCADE"
        uuid tag_id PK,FK "CASCADE"
    }
    pipeline_runs {
        uuid id PK
        string provider "adf / airflow / dbt"
        uuid connection_id FK "CASCADE"
        string provider_run_id "unique per provider"
        string pipeline_or_dag_id
        string env
        string status
        timestamptz started_at
        timestamptz finished_at
        string failure_reason
        timestamptz last_updated_at "staleness guard for the polling upsert"
    }
    trigger_bindings {
        uuid id PK
        string provider "adf / airflow / dbt / suite (ADR 0051)"
        string pipeline_or_dag_id "or the upstream suite id"
        string env
        uuid suite_id FK "CASCADE"
        bool enabled
    }
    schedules {
        uuid id PK
        uuid suite_id FK "CASCADE"
        string cron "5-field, evaluated in timezone"
        string timezone "IANA name, default UTC"
        bool enabled
        timestamptz next_run_at "precomputed next fire"
        timestamptz last_run_at "last tick that started a run"
        timestamptz last_skipped_at "last due tick that started nothing"
        string last_skip_reason "run_in_flight / invalid_target / imported_suite"
        uuid created_by FK "SET NULL"
    }
    suite_notifications {
        uuid id PK
        uuid suite_id FK "CASCADE — unique, one row per suite"
        bool enabled
        string alert_on "fail / warn / always"
        string webhook_secret_ref "per-suite Teams webhook, SecretStore key"
        string slack_webhook_secret_ref "per-suite Slack webhook ref"
        string email_recipients "not secret"
        bool auto_resolve_incidents "default true (ADR 0034)"
    }
    notification_channels {
        uuid id PK
        string name "admin-chosen label"
        string type "teams / slack / email / webhook"
        string webhook_secret_ref "teams / slack — SecretStore key"
        string email_recipients "email — not secret"
        string webhook_url "webhook — plus hmac_secret_ref, payload_template, auth_header_name, auth_header_secret_ref"
        uuid created_by FK "SET NULL"
    }
    suite_notification_channels {
        uuid suite_id PK,FK "CASCADE"
        uuid channel_id PK,FK "RESTRICT - unlink before deleting a live channel"
    }
    channel_deliveries {
        uuid id PK
        uuid suite_id FK "CASCADE"
        string channel_type "teams / slack / email / webhook"
        uuid channel_id FK "CASCADE; NULL = the suite's own destination"
        string destination_key "'suite' or the channel id; unique with suite_id + channel_type"
        uuid run_id FK "SET NULL"
        string outcome "delivered / failed / skipped (last attempt)"
        string reason "closed code, never error text"
        timestamptz delivered_at "last accepted alert"
    }
    workspace_health {
        string key PK "signal name, e.g. orchestration_poll_staleness"
        timestamptz alerted_at "set only after a publish succeeded"
        jsonb payload
    }
    privacy_settings {
        int id PK "singleton — zero-sample switch"
        bool zero_sample_mode "effective state is the env floor OR this"
        uuid updated_by FK "SET NULL on erasure"
    }
    scoring_settings {
        int id PK "singleton — health-score weights"
        numeric warn_weight "default 0.5; 0 <= warn <= fail <= critical, critical > 0"
        numeric fail_weight "default 1.0"
        numeric critical_weight "default 2.0, also the normaliser"
        uuid updated_by FK "SET NULL on erasure"
    }
    coverage_settings {
        int id PK "singleton — automatic baseline sensitivity (ADR 0047)"
        jsonb config "absent row = built-in defaults"
        uuid updated_by FK "SET NULL on erasure"
    }
    telemetry_settings {
        int id PK "singleton — usage-telemetry opt-in (ADR 0050)"
        bool enabled "default false"
        uuid updated_by FK "SET NULL on erasure"
    }
    seasonal_periods {
        uuid id PK
        string name "unique case-insensitively"
        string kind "recurring (month-day range, may wrap the year) / dated"
        smallint start_month "recurring only, with start_day / end_month / end_day"
        date start_date "dated only, with end_date"
        string series "dated only — occurrences of one period (ADR 0048)"
        uuid created_by FK "SET NULL on erasure"
        uuid updated_by FK "SET NULL on erasure"
    }
    llm_settings {
        int id PK "singleton — provider config (ADR 0042)"
        string provider "anthropic / openai_compatible / snowflake_cortex"
        string base_url "openai_compatible only — the credential's destination"
        string model
        string api_key_secret_ref "SecretStore ref; none for snowflake_cortex"
        uuid connection_id FK "snowflake_cortex only — runs under that connection (SET NULL)"
        string structured_output "native / prompt_json"
        bool enabled "default false — no row or disabled means no LLM features"
    }
    llm_invocations {
        uuid id PK
        string kind "ping / sql_generation / check_suggestion / rca_narrative"
        string status "pending / running / succeeded / failed"
        uuid requested_by_user_id FK "SET NULL - the record outlives the requester"
        uuid suite_id FK "SET NULL - the cost record outlives its scope"
        jsonb request "the caller's ask — never warehouse values"
        string context_fingerprint "sha256 of the assembled prompt"
        jsonb response
        string error
        int input_tokens "+ output_tokens, duration_ms"
    }
    notifications {
        uuid id PK
        uuid user_id FK "CASCADE — the recipient's own feed"
        uuid suite_id FK "CASCADE"
        uuid run_id FK "SET NULL — the entry outlives the run"
        uuid incident_id FK "SET NULL"
        string severity "pass / warn / fail / critical / error"
        string title
        text body "check names only, never an observed value"
        string deep_link "/results/<run_id>"
        timestamptz read_at "NULL = unread"
    }
    incidents {
        uuid id PK
        uuid asset_id FK "CASCADE (ADR 0034)"
        uuid check_id FK "CASCADE — at most one active per (asset, check)"
        uuid suite_id FK "CASCADE — authz + routing"
        string status "open / acknowledged / resolved"
        string resolved_by "user / auto"
        string resolution "fixed / expected_change / false_positive"
        int occurrence_count "repeat failures attach, not duplicate"
        timestamptz last_seen_at
        timestamptz acknowledged_at "+ acknowledge_note"
        uuid acknowledged_by FK "SET NULL"
        timestamptz resolved_at "+ resolution_note"
        uuid resolved_by_user_id FK "SET NULL"
        uuid prior_incident_id FK "SET NULL — reopen chain"
        jsonb evidence "deterministic evidence card, no sample rows"
    }

    users ||--o{ api_keys : "PATs (CASCADE)"
    users |o--o{ workspace_members : "invited_by (SET NULL)"
    users ||--o{ sessions : "browser sessions (CASCADE)"
    users |o--o{ connections : "created_by (SET NULL)"
    users |o--o{ suites : "created_by (SET NULL)"
    users |o--o{ contracts : "created_by (SET NULL)"
    users |o--o{ schedules : "created_by (SET NULL)"
    users ||--o{ shares : "grantee (CASCADE)"
    users |o--o{ connection_versions : "changed_by (SET NULL)"
    users |o--o{ check_versions : "changed_by (SET NULL)"
    users |o--o{ audit_events : "actor_user_id (SET NULL)"
    users |o--o{ llm_invocations : "requested_by (SET NULL)"
    suites |o--o{ llm_invocations : "context scope (SET NULL)"
    connections |o--o| llm_settings : "Cortex connection (SET NULL)"

    connections ||--o{ connection_versions : "config history (CASCADE)"
    connections ||--o{ suites : "datasource for (NO ACTION)"
    connections ||--o{ pipeline_runs : "orchestrator connection (CASCADE)"
    connections |o--o{ assets : "provenance hint (SET NULL)"

    users |o--o{ assets : "owner_user_id (SET NULL)"
    assets |o--o{ suites : "resolved target (SET NULL)"
    assets |o--o{ runs : "stamped at dispatch (SET NULL)"
    assets ||--o{ asset_column_classifications : "detected on (CASCADE)"
    users |o--o{ asset_column_classifications : "dismissed_by (SET NULL)"
    assets ||--o{ lineage_edges : "upstream (CASCADE)"
    assets ||--o{ lineage_edges : "downstream (CASCADE)"
    connections |o--o{ lineage_edges : "refreshed by (CASCADE)"

    suites ||--o{ checks : "contains (CASCADE)"
    contracts |o--o{ suites : "enforced by (SET NULL)"
    connections |o--o{ checks : "comparison source (RESTRICT)"
    suites ||--o{ runs : "executed as (CASCADE)"
    suites ||--o{ result_status_hourly : "summarised as (CASCADE)"
    suites ||--o{ shares : "shared via (CASCADE)"
    suites ||--o{ trigger_bindings : "triggered by (CASCADE)"
    suites ||--o{ schedules : "scheduled by (CASCADE)"
    suites ||--o| suite_notifications : "alert config (CASCADE)"
    suites ||--o{ suite_notification_channels : "linked channels (CASCADE)"
    notification_channels ||--o{ suite_notification_channels : "referenced by (RESTRICT)"
    suites ||--o{ channel_deliveries : "last delivery per destination (CASCADE)"
    notification_channels |o--o{ channel_deliveries : "delivery outcomes (CASCADE)"
    users |o--o{ notification_channels : "created_by (SET NULL)"

    checks ||--o| monitor_baselines : "diff reference (CASCADE)"
    users |o--o{ monitor_baselines : "captured_by (SET NULL)"
    suites ||--o{ check_suggestions : "review queue (CASCADE)"
    checks |o--o{ check_suggestions : "created on accept (SET NULL)"
    users |o--o{ check_suggestions : "decided_by (SET NULL)"
    checks ||--o{ check_versions : "config history (CASCADE)"
    suites ||--o{ suite_tags : "labelled (CASCADE)"
    assets ||--o{ asset_tags : "labelled (CASCADE)"
    connections ||--o{ connection_tags : "labelled (CASCADE)"
    checks ||--o{ check_tags : "labelled (CASCADE)"
    tags ||--o{ suite_tags : "assigned to (CASCADE)"
    tags ||--o{ asset_tags : "assigned to (CASCADE)"
    tags ||--o{ connection_tags : "assigned to (CASCADE)"
    tags ||--o{ check_tags : "assigned to (CASCADE)"
    checks ||--o{ results : "evaluated as (CASCADE)"
    runs ||--o{ results : "produces (CASCADE)"

    assets ||--o{ incidents : "anchored to (CASCADE)"
    checks ||--o{ incidents : "anchored to (CASCADE)"
    suites ||--o{ incidents : "authz + routing (CASCADE)"
    incidents |o--o| incidents : "reopen chain — prior_incident_id (SET NULL)"
    users ||--o{ notifications : "recipient (CASCADE)"
    suites ||--o{ notifications : "scope (CASCADE)"
    runs |o--o{ notifications : "deep-link anchor (SET NULL)"
    incidents |o--o{ notifications : "deep-link anchor (SET NULL)"

    pipeline_runs ||..o{ runs : "triggered_by marker (no FK)"
    trigger_bindings }o..o{ pipeline_runs : "(provider, pipeline, env) match (no FK)"
```

### Reading notes

- **Conventions left out of the diagram:** every table has a UUID primary key and
  `created_at`; editable entities also carry `updated_at`. Status and type columns are
  `TEXT` with `CHECK` constraints, not native enums.
- **Authorization is two axes.** The stored workspace role (`users.role`) gates whole classes
  of action, such as connection changes (Admin only). The per-suite grant (`shares`) gates
  individual suites. Grants are `view` or `edit`; `admin` is legal in the `CHECK` but never
  granted, because Admins see every suite implicitly. A suite's owner is
  `suites.created_by`, not a share. See ADR [0033](../adr/0033-workspace-roles-rbac.md).
- **Deletes.** Deleting a suite deletes its checks, runs, results, shares, bindings,
  schedules, notification config and incidents. Deleting a connection deletes its version
  history and pipeline runs, and is refused while suites use it. Version snapshots survive
  their author (`SET NULL`), not their entity (ADR [0020](../adr/0020-history-and-audit-strategy.md)).
- **`pipeline_runs` ≠ `runs`, with no FK between them.** A triggered run carries the marker
  `runs.triggered_by = '<provider>:<pipeline_or_dag_id>:<provider_run_id>'`, or
  `suite:<suite_id>:<run_id>` when another suite triggered it (ADR 0051). Readers reconstruct
  the marker and compare, and fail closed when more than one pipeline run matches. A partial
  unique index on `runs (suite_id, triggered_by)` makes triggering idempotent per event.
- **Uniqueness:** one ADF or Airflow connection per `(type, env)`, one dbt connection per
  `(type, env, project_name)` (datasources may repeat); one
  `suite_notifications` row per suite; one share per `(suite, user)`.
- **No secret is stored in these tables.** `*_secret_ref` columns hold SecretStore keys.

## Runtime flows

### Suite run lifecycle

A run is created by the API (manual or MCP), by beat (a schedule, checked every minute), by
an orchestration event, by a gate request, or by another suite's passing run. From there
every run takes the same path:

```mermaid
sequenceDiagram
    autonumber
    participant Trig as Trigger<br/>(API · beat · pipeline event · upstream suite)
    participant API as FastAPI / beat
    participant PG as PostgreSQL
    participant BR as Redis broker
    participant W as Celery worker (run_suite)
    participant KV as SecretStore (Key Vault)
    participant DS as Datasource
    participant Pub as ResultPublisher

    Trig->>API: trigger suite run
    API->>PG: INSERT runs (status=queued, triggered_by)
    API->>BR: send_task run_suite(run_id)
    Note over API,BR: broker down → run marked failed,<br/>never left queued
    API->>PG: store celery_task_id (for cancel)

    BR->>W: deliver task
    W->>PG: not queued any more? stop. Mark starting, reserve worker memory,<br/>or re-queue (queued_reason = awaiting_worker_memory)
    W->>PG: load suite, connection, checks, target
    W->>KV: get connection credential (secret_ref)
    W->>W: CheckRunner for connection.type (ADR 0011)
    Note over W,KV: any setup failure → run failed
    W->>PG: UPDATE runs SET status=running
    W->>DS: execute each check by kind (ADR 0012)
    Note over W,DS: flat-file batch absent → checks skip,<br/>run still succeeds
    DS-->>W: one outcome per check
    W->>W: severity.resolve_status (ADR 0005 / 0016)
    W->>PG: INSERT results (status, metric_value, redacted sample)
    W->>PG: UPDATE runs SET status=succeeded<br/>(failed = the runner raised)
    W->>PG: open, update or resolve incidents
    W->>Pub: publish_run_outcome — snooze → dedup → route by severity
    W->>PG: queue suites bound to this suite (ADR 0051)
    Note over W,Pub: each post-run step is fail-soft:<br/>it never changes the stored run
```

OpenLineage start and end events bracket the execution when an emitter is configured.

Key sources: [`worker/tasks.py`](https://github.com/TheurgicDuke771/DataQ/blob/main/backend/app/worker/tasks.py) (`run_suite`), [`services/run_service.py`](https://github.com/TheurgicDuke771/DataQ/blob/main/backend/app/services/run_service.py), [`services/run_dispatch.py`](https://github.com/TheurgicDuke771/DataQ/blob/main/backend/app/services/run_dispatch.py), [`services/severity.py`](https://github.com/TheurgicDuke771/DataQ/blob/main/backend/app/services/severity.py), [`alerting/dispatch.py`](https://github.com/TheurgicDuke771/DataQ/blob/main/backend/app/alerting/dispatch.py).

### Orchestration event flow

How an ADF, Airflow or dbt outcome becomes, at most, a triggered suite run. Every provider
goes through the `OrchestrationProvider` seam (ADR [0004](../adr/0004-orchestration-abstraction.md)):

```mermaid
sequenceDiagram
    autonumber
    participant ORC as ADF / Airflow / dbt
    participant FE as Frontend nginx (public)
    participant API as FastAPI (internal)
    participant KV as SecretStore (Key Vault)
    participant PG as PostgreSQL
    participant BR as Redis broker

    Note over ORC: pipeline / DAG / dbt build ends
    ORC->>FE: POST /api/v1/orchestration/events/{adf, airflow, dbt}<br/>(ADF via Azure Monitor alert · Airflow and dbt via callback)
    FE->>API: same-origin proxy
    API->>KV: load receiver secret
    API->>API: authenticate — ADF: URL token, constant-time (ADR 0006)<br/>Airflow / dbt: HMAC-SHA256 over the raw body (ADR 0007 / 0029)
    API->>API: OrchestrationProvider.parse → RunUpdate or AlertPing

    alt AlertPing — an Azure Monitor alert with no run detail
        API->>BR: enqueue a targeted poll
        API-->>ORC: 200 (status = reconciling)
    else RunUpdate
        API->>PG: upsert pipeline_runs ON (provider, provider_run_id)
        alt succeeded
            API->>PG: match enabled trigger_bindings (provider, pipeline_or_dag_id, env)
            API->>PG: INSERT runs, triggered_by marker<br/>ON CONFLICT DO NOTHING
            API->>BR: dispatch run_suite per new run
        else failed
            API->>API: alert only — failures never trigger suites
        end
        API-->>ORC: 200 (status = recorded)
    end

    Note over API,PG: fallback — every 10 min beat polls each orchestrator (REST API,<br/>or dbt's run_results.json) over 15 min into the same path;<br/>every 30 min a sweep covers the last hour
```

**Gate requests** (ADR 0046). A pipeline stage can call `POST /api/v1/orchestration/gate`
with a user credential (usually a PAT) to start its bound suites for this pipeline run and poll for the verdict, or
only read it. It uses the same bindings and markers, so it is idempotent with the event
path. DataQ never pauses or fails the pipeline; the pipeline acts on the answer.

Key sources: [`api/v1/orchestration.py`](https://github.com/TheurgicDuke771/DataQ/blob/main/backend/app/api/v1/orchestration.py), [`services/orchestration_service.py`](https://github.com/TheurgicDuke771/DataQ/blob/main/backend/app/services/orchestration_service.py), [`worker/tasks.py`](https://github.com/TheurgicDuke771/DataQ/blob/main/backend/app/worker/tasks.py) (`poll_orchestration_runs`, `recover_orchestration_gaps`).

## Status semantics

### Run lifecycle

`runs.status` describes **execution, not data quality**: a run whose checks all failed is
still `succeeded`.

```mermaid
stateDiagram-v2
    [*] --> queued : created (API · schedule · trigger)
    queued --> running : worker picks up
    queued --> cancelled : user cancel
    queued --> failed : dispatch/setup failure · reaper
    running --> succeeded : execution completed
    running --> cancelled : user cancel
    running --> failed : runner raised · reaper
    succeeded --> [*]
    failed --> [*]
    cancelled --> [*]
```

- **`succeeded` means executed.** The data-quality outcome is in `results.status`.
- **Cancel works on any unfinished run.** The API sets `cancelled` and revokes the Celery
  task where it can; the worker also checks the status before it starts.
- **The reaper** fails runs stuck in `queued` or `running` past
  `STUCK_RUN_THRESHOLD_MINUTES` (default 60): a task never published, or a worker that died.
  A `queued` run no worker has picked up fails sooner, past
  `STUCK_QUEUED_RUN_THRESHOLD_MINUTES` (default 30), when the broker holds no message at all:
  its task was lost with the broker. A worker marks a run `queued_reason = starting` when it
  picks it up and moves it to `running` only if it is still `queued`, so a late delivery of
  a failed run does nothing.

### Result status derivation

`results.status` has two families: four **severity tiers** (ADR [0005](../adr/0005-severity-tier-weights.md))
and two **operational statuses**. Only the tiers count toward the health score (weights
default to 0.5 / 1.0 / 2.0 for warn / fail / critical, and an Admin can change them).
`skip` and `error` are left out of the score.

```mermaid
flowchart TD
    O["CheckOutcome (from the runner)"] --> E{"runner could evaluate it?"}
    E -- "no — evaluation raised" --> ERR["error — operational<br/>no tier · no metric · message in observed_value"]
    E -- yes --> S{"flat-file batch landed?<br/>(decided before execution)"}
    S -- no --> SKIP["skip — operational<br/>not evaluated"]
    S -- yes --> M{"thresholds set AND a<br/>bandable metric_value?"}
    M -- "no — binary fallback (ADR 0005)" --> BIN{"check passed?"}
    BIN -- yes --> PASS[pass]
    BIN -- no --> FAIL[fail]
    M -- yes --> BAND["band unexpected-% (0-100, higher = worse)<br/>against warn / fail / critical (ADR 0016)"]
    BAND --> TIER["pass / warn / fail / critical<br/>thresholds override the check's own verdict"]

    classDef op fill:#F1EFE8,stroke:#5F5E5A,color:#444441
    classDef tier fill:#E6F1FB,stroke:#185FA5,color:#0C449C
    class ERR,SKIP op
    class PASS,FAIL,TIER tier
```

The decision lives in one function, [`services/severity.py`](https://github.com/TheurgicDuke771/DataQ/blob/main/backend/app/services/severity.py)
(`resolve_status`), shared by runs and the check-editor dry run, so a preview cannot
disagree with the run it previews.

## Trust boundaries & authentication

What crosses each boundary and which credential it carries. The security model behind it
is on [Security & data handling](../security/overview.md).

```mermaid
flowchart LR
    subgraph internet["🌍 Untrusted — public internet"]
        B["Browser (React SPA)"]
        AI["AI clients (MCP)"]
        WH["ADF / Airflow / dbt"]
    end
    IDP["🔑 OIDC authority<br/>(Azure AD, Cognito, any OIDC issuer)"]
    subgraph aca["🟦 Trust boundary — Container Apps environment"]
        FE["Frontend nginx — sole public ingress (TLS)<br/>SPA + non-secret runtime auth config"]
        API["FastAPI — internal ingress only<br/>authenticates every request itself"]
        WK["Celery worker — no ingress"]
        BT["Celery beat — no ingress"]
    end
    subgraph backing["🔒 Credentialed backing services"]
        KV["Key Vault (connection, channel, webhook secrets)"]
        PG[("PostgreSQL — least-privilege app role")]
        RD[("Redis — password auth")]
        APPI["App Insights (redacted logs + traces)"]
    end
    subgraph egress["🌐 Outbound — credentials fetched per use"]
        DS["Datasources"]
        AL["Teams / Slack / webhook channels · SMTP"]
        OAPI["Orchestrator REST APIs and dbt artifacts (polling)"]
        LLM["LLM provider — off by default<br/>(masked profile stats or a redacted observed value,<br/>never raw samples)"]
        EXT["OpenLineage endpoint · tamper anchor<br/>(both off by default)"]
    end

    B -- "OIDC auth-code + PKCE" --> IDP
    B -- "HTTPS · bearer JWT or session cookie on /api" --> FE
    AI -- "PAT, or the OIDC bearer, on /mcp" --> FE
    WH -- "ADF: URL token (ADR 0006)<br/>Airflow / dbt: HMAC-SHA256 signature (ADR 0007 / 0029)<br/>gate: PAT" --> FE
    FE -- "same-origin proxy /api · /mcp · /healthz" --> API
    API -- "JWT / PAT / session validated<br/>+ role + per-suite authz + sample redaction" --> API
    API -- "enqueue tasks" --> RD
    RD -- "deliver tasks" --> WK
    BT -- "schedule tick, enqueue tasks" --> RD
    API -- "managed identity" --> KV
    WK -- "managed identity" --> KV
    API --> PG
    WK --> PG
    BT --> PG
    API --> APPI
    WK --> APPI
    BT --> APPI
    WK -- "checks / monitor SQL" --> DS
    WK -- "run-outcome alerts · sign-in codes" --> AL
    WK -- "10-min poll fallback" --> OAPI
    WK -- "llm queue" --> LLM
    WK -- "run events · chain head" --> EXT

    classDef hub fill:#E6F1FB,stroke:#185FA5,color:#0C449C
    classDef ext fill:#F1EFE8,stroke:#5F5E5A,color:#444441
    classDef sec fill:#FAEEDA,stroke:#854F0B,color:#633806
    classDef out fill:#E1F5EE,stroke:#0F6E56,color:#085041
    class FE,API,WK,BT hub
    class B,AI,WH,IDP ext
    class KV,PG,RD,APPI sec
    class DS,AL,OAPI,LLM,EXT out
    style internet fill:#F7F6F2,stroke:#5F5E5A
    style aca fill:#F4F9FE,stroke:#185FA5
    style backing fill:#FDF7EC,stroke:#854F0B
    style egress fill:#F0FBF7,stroke:#0F6E56
```

- **No perimeter trust.** The API validates every request's credential itself even though
  only the frontend can reach it: the OIDC bearer, a PAT, or a session cookie.
- **Requests without a user credential:** the three webhook receivers (each with its own
  secret, compared in constant time and never logged), the email sign-in and logout
  endpoints, and the `/healthz` and `/readyz` probes.
- **Nothing secret is in an image or sent to the browser.** The frontend's runtime
  `DATAQ_AUTH_*` values are public OIDC metadata (ADR [0028](../adr/0028-cloud-neutral-image-runtime-config-generic-oidc.md)).
  Real secrets are read from the secret store when used.
- **MCP is fail-closed.** With no sign-in mode configured, `/mcp` is not mounted (ADR [0008](../adr/0008-mcp-server.md)).

## Key invariants

- **Orchestration providers are not datasources.** They write `pipeline_runs`, never `runs`
  directly, and bindings map `(provider, pipeline_or_dag_id, env)` to suites.
- **Suite runs execute only on the worker.** The API dispatches a task. The exceptions are
  the interactive authoring aids, the check dry run (`POST /suites/{id}/checks/dryrun`) and
  the column profiler (`POST /suites/{id}/profile`), which run one check or one profile
  synchronously in a thread pool and store nothing.
- **The worker consumes two queues** (`-Q celery,llm`). Suite runs and beat tasks use
  `celery`. LLM calls (`llm_invoke`) and sign-in mail (`send_otp_code`) use `llm`, so a
  backlog of suite runs never delays them. It is one worker process, not two deployments.
- **Beat is its own process and runs exactly once.** It only enqueues tasks, so a worker
  crash or out-of-memory kill cannot stop schedules, polling or daily sweeps. A second beat
  would fire every periodic task twice, so every stack runs one replica.
- **Worker memory is budgeted.** The worker runs two prefork children by default
  (`WORKER_CONCURRENCY`) and recycles a child past `WORKER_MAX_MEMORY_PER_CHILD_KB`. A run
  that would not fit waits as `awaiting_worker_memory` rather than failing.
- **`/mcp` reuses the service layer.** Its 61 tools (36 read-only, 19 that change state, 6
  live-probe tools gated like writes) wrap the same services, role checks, suite
  authorization and redaction as REST. They add no logic of their own.
- **Secrets come from the secret store** (Key Vault, Secrets Manager or OpenBao, ADR
  [0039](../adr/0039-openbao-self-hosted-secret-backend.md)). Local development may use the
  `env` backend (`KV_SECRET_*` variables). No credential is hardcoded.
- **Interactive API docs are off in production** (`ENVIRONMENT=prod`).
