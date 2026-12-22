# Configuration

Every setting the backend reads (api, worker and beat), generated from the code. Set each
as an environment variable, or in the `.env.app` file the backend reads from its working
directory. Names are not case-sensitive. An unknown name in `.env.app` refuses to boot.

Settings that depend on each other are checked at startup: a half-configured generic
OIDC or email OTP sign-in, secret store, tamper anchor or telemetry sink stops the boot
with a message naming what is missing. Values marked as secrets belong in your platform's
secret manager, never in a file you commit.

160 settings in 29 groups.

## Runtime

| Variable | Type | Default | What it does |
|---|---|---|---|
| `ENVIRONMENT` | `dev` \| `staging` \| `prod` | `dev` | Deployment tier. `prod` hides the interactive API docs (`/docs`, `/redoc`, `/openapi.json`); the dev sign-in bypass is honoured only with `dev`. |
| `LOG_LEVEL` | `DEBUG` \| `INFO` \| `WARNING` \| `ERROR` \| `CRITICAL` | `INFO` | Minimum level of the structured logs every service writes. |

## Database and broker

| Variable | Type | Default | What it does |
|---|---|---|---|
| `DATABASE_URL` | string | `postgresql+psycopg2://localhost:5432/dataq` | SQLAlchemy URL of DataQ's own PostgreSQL database. It carries the password, so inject it from your secret manager; the default has no credential and only suits a local database. |
| `REDIS_URL` | string | `redis://localhost:6379/0` | Redis URL of the Celery broker. It holds no state you need to keep. |

## Telemetry and metrics

| Variable | Type | Default | What it does |
|---|---|---|---|
| `APPLICATIONINSIGHTS_CONNECTION_STRING` | string | *unset* | Azure Application Insights connection string. Set, logs, traces and any enabled metrics export there; it can run beside the OTLP exporter. |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | string | *unset* | Base URL of an OTLP/HTTP collector (the signal paths are appended). Set, logs, traces and any enabled metrics export there. |
| `TELEMETRY_SINK` | `off` \| `file` \| `otlp` | `off` | Where product-usage telemetry goes, once an admin also opts in from the app. `off` sends nothing; `file` appends JSON lines to `TELEMETRY_FILE_PATH`; `otlp` exports through the exporters above. Refuses to boot if the chosen sink has nowhere to deliver. |
| `TELEMETRY_FILE_PATH` | string | *empty* | File the `file` telemetry sink appends to. Required when `TELEMETRY_SINK=file`. |
| `TELEMETRY_EXPORT_INTERVAL_S` | integer (≥ 1, ≤ 3600) | `60` | Seconds between usage-telemetry exports. |
| `PLATFORM_METRICS_ENABLED` | boolean | `false` | Export platform metrics over the configured exporters. Needs an OTLP endpoint or Application Insights, or the app refuses to boot. |
| `PLATFORM_METRICS_INTERVAL_S` | integer (≥ 5, ≤ 3600) | `60` | Seconds between platform-metric exports; also how often the API refreshes the snapshot it reports. |

## Lineage

| Variable | Type | Default | What it does |
|---|---|---|---|
| `OPENLINEAGE_URL` | string | *unset* | OpenLineage endpoint DataQ posts run events to. Unset, nothing is emitted. |
| `OPENLINEAGE_DISABLED` | boolean | `false` | Turn OpenLineage emission off even when a transport is configured. |
| `LINEAGE_PROVIDER` | string | *empty* | Lineage catalog DataQ pulls from. Only `marquez` is implemented; empty turns the pull off. |
| `MARQUEZ_URL` | string | *unset* | Marquez API base URL. Required with `LINEAGE_PROVIDER=marquez`. |
| `WAREHOUSE_LINEAGE_ENABLED` | boolean | `true` | Pull lineage from the warehouses themselves (Snowflake `ACCOUNT_USAGE`, Databricks `system.access`) once a day. Set false when the connection's principal lacks those grants, so the refresh does nothing instead of failing. |
| `LINEAGE_CLASSIFICATION_PROPAGATION` | boolean | `true` | Mask a column whose recorded upstream column is tagged sensitive. It only ever adds masking; false turns propagation off. |
| `WAREHOUSE_LINEAGE_MAX_SEEDS` | integer | `500` | Most tables one Snowflake lineage refresh walks, a bound on its latency and cost. |
| `WAREHOUSE_LINEAGE_MAX_COLUMN_SEEDS` | integer (≥ 0) | `300` | Most column-level lineage lookups one Snowflake refresh makes, for views and dynamic tables whose column lineage nothing else recorded. 0 skips that pass. |
| `LINEAGE_STALE_AFTER_HOURS` | integer | `48` | Hours after which a warehouse lineage source shows as stale even without an error, which catches a refresh that silently stopped. 0 disables. |

## Orchestration health

| Variable | Type | Default | What it does |
|---|---|---|---|
| `POLL_STALENESS_ALERT_AFTER_S` | integer | `1800` | Seconds without a successful orchestration poll before the workspace alerts. Checked by the API process. 0 disables. |
| `PIPELINE_BASELINE_Z_THRESHOLD` | number (≥ 0) | `3.0` | Standard deviations from its recent runs' duration at which a bound pipeline's successful run alerts, as it does when the pipeline is overdue. 0 turns both off; a failed run still alerts. |
| `TRIGGER_ENV_NEAR_MISS_RECENT_HOURS` | integer (≥ 0) | `48` | Hours an orchestration event that matched a binding in every way but its environment stays flagged in workspace health. |

## Residency and privacy

| Variable | Type | Default | What it does |
|---|---|---|---|
| `DEPLOYMENT_REGION` | string | *empty* | The data-residency jurisdiction you declare, shown on the admin deployment-posture page. A declaration only: your infrastructure decides where data actually lives. |
| `SAMPLE_FAILURES_RETENTION_DAYS` | integer | `30` | Days stored failing-row samples are kept; a daily sweep then scrubs them and keeps the result and its metric. 0 or less keeps them forever. |
| `PRIVACY_ZERO_SAMPLE_MODE` | boolean | `false` | Never store a failing-row sample or the value that provoked a monitor. True pins the mode on; an admin can also turn it on in the app, but cannot turn off what this pins. |

## Audit log and tamper anchor

| Variable | Type | Default | What it does |
|---|---|---|---|
| `AUDIT_RETENTION_DAYS` | integer | `365` | Days audit-log entries are kept before the retention sweep removes them. |
| `TAMPER_ANCHOR` | `none` \| `webhook` \| `object_lock` | `none` | Where the head of the audit hash chain is published so tampering can be proved. `none` computes the chain without publishing it; `webhook` posts each head to a URL; `object_lock` writes it as a write-once object. |
| `TAMPER_ANCHOR_WEBHOOK_URL` | string | *empty* | URL each chain head is posted to. Required with `TAMPER_ANCHOR=webhook`. |
| `TAMPER_ANCHOR_WEBHOOK_SECRET` | string | *empty* | Key that signs each webhook post. A secret: inject it from your secret manager. Required with `TAMPER_ANCHOR=webhook`. |
| `TAMPER_ANCHOR_OBJECT_LOCK_PROVIDER` | `s3` \| `azure` | `s3` | Write-once store for `object_lock`: S3 Object Lock (AWS or an S3-compatible store) or an Azure immutable blob. |
| `TAMPER_ANCHOR_OBJECT_LOCK_BUCKET` | string | *empty* | S3 bucket or Azure container that holds the anchors. Required with `object_lock`. |
| `TAMPER_ANCHOR_OBJECT_LOCK_PREFIX` | string | `audit-anchors` | Object-name prefix for the anchors. Must not be blank. |
| `TAMPER_ANCHOR_OBJECT_LOCK_RETENTION_DAYS` | integer | `365` | Days each anchor object is locked. At least 1. |
| `TAMPER_ANCHOR_OBJECT_LOCK_MODE` | `COMPLIANCE` \| `GOVERNANCE` | `COMPLIANCE` | Lock strength. S3: `COMPLIANCE` (nobody can shorten it) or `GOVERNANCE` (a principal with `s3:BypassGovernanceRetention` can). Azure: a locked or unlocked immutability policy. |
| `TAMPER_ANCHOR_OBJECT_LOCK_SECRET_NAME` | string | *empty* | Secret-store key holding the store's credential: the S3 secret access key, or the Azure SAS token or service-principal client secret. Required with `object_lock`. |
| `TAMPER_ANCHOR_OBJECT_LOCK_ACCESS_KEY_ID` | string | *empty* | S3 access key id. Required with the `s3` provider. |
| `TAMPER_ANCHOR_OBJECT_LOCK_REGION` | string | *empty* | S3 region. Required with the `s3` provider unless an endpoint URL is set. |
| `TAMPER_ANCHOR_OBJECT_LOCK_ENDPOINT_URL` | string | *empty* | Endpoint of an S3-compatible store such as MinIO. Empty uses AWS. |
| `TAMPER_ANCHOR_OBJECT_LOCK_ADDRESSING_STYLE` | `auto` \| `path` \| `virtual` | `auto` | S3 addressing: `path`, `virtual`, or `auto` to let the client choose. |
| `TAMPER_ANCHOR_OBJECT_LOCK_ACCOUNT_URL` | string | *empty* | Azure storage account URL (`https://…`). Required with the `azure` provider. |
| `TAMPER_ANCHOR_OBJECT_LOCK_AUTH_TYPE` | `sas` \| `service_principal` | `sas` | How DataQ authenticates to Azure storage: a SAS token or a service principal. |
| `TAMPER_ANCHOR_OBJECT_LOCK_TENANT_ID` | string | *empty* | Azure tenant id. Required with `service_principal` auth. |
| `TAMPER_ANCHOR_OBJECT_LOCK_CLIENT_ID` | string | *empty* | Azure client id. Required with `service_principal` auth. |
| `TAMPER_ANCHOR_OBJECT_LOCK_LEGAL_HOLD` | boolean | `false` | Azure only: also place a legal hold on each anchor blob. |

## Retention sweeps

| Variable | Type | Default | What it does |
|---|---|---|---|
| `OTP_CODES_RETENTION_HOURS` | integer | `24` | Hours used and expired sign-in codes are kept before the sweep deletes them. |
| `AUTH_SESSIONS_RETENTION_DAYS` | integer | `7` | Days a sign-in session is kept after it expired or was revoked; a daily sweep then deletes it. 0 or less keeps them. |
| `NOTIFICATIONS_RETENTION_DAYS` | integer | `90` | Days in-app notifications are kept, read or not. 0 or less keeps them forever. |
| `LLM_CONTENT_RETENTION_DAYS` | integer | `90` | Days before an LLM request's free text and the model's output are cleared (a narrative waits while its incident is active). The row itself, the audit and cost record, follows `AUDIT_RETENTION_DAYS`. 0 or less keeps the content. |

## Reapers and workers

| Variable | Type | Default | What it does |
|---|---|---|---|
| `STUCK_RUN_THRESHOLD_MINUTES` | integer | `60` | Minutes after which a run still not finished is failed as stuck. |
| `STUCK_QUEUED_RUN_THRESHOLD_MINUTES` | integer | `30` | Minutes after which a queued run no worker has picked up is failed, but only while the broker holds no message at all (its task was lost). A backlog waits for `STUCK_RUN_THRESHOLD_MINUTES` instead. 0 or less turns this off. |
| `LLM_INVOCATION_PENDING_THRESHOLD_MINUTES` | integer | `30` | Minutes after which an LLM request no worker has started is failed as lost. |
| `LLM_INVOCATION_RUNNING_THRESHOLD_MINUTES` | integer | `20` | Minutes after which a started LLM request is failed as abandoned, for a worker killed mid-call. |
| `WORKER_MAX_MEMORY_PER_CHILD_KB` | integer | `1500000` | Resident memory (KiB) past which a worker child is replaced after its task, so one large run cannot raise the worker's baseline for good. 0 disables. |
| `WORKER_CONCURRENCY` | integer | `2` | Worker processes per worker container. Raise it only with the memory to match: the default fits a 2 GiB worker. |

## Assets and coverage

| Variable | Type | Default | What it does |
|---|---|---|---|
| `ASSET_ORPHAN_RETENTION_DAYS` | integer | `30` | Days an asset that disappeared from its datasource is kept before the sweep removes it. |
| `ASSET_INVENTORY_MAX_TABLES` | integer | `2000` | Most tables one connection's inventory sync records per sync. |
| `AUTO_COVERAGE_MAX_ASSETS` | integer (≥ 0) | `500` | Most tables automatic coverage watches per connection; each costs a daily warehouse query. 0 means no cap. |

## Orphan-secret sweep

| Variable | Type | Default | What it does |
|---|---|---|---|
| `SECRET_ORPHAN_GRACE_DAYS` | integer | `30` | Days a secret-store entry no connection references is left alone before the sweep reports or deletes it. |
| `SECRET_ORPHAN_PURGE` | boolean | `false` | Let the orphan-secret sweep delete what it finds. False only reports. |

## Scheduler watchdog

| Variable | Type | Default | What it does |
|---|---|---|---|
| `BEAT_WATCHDOG_STALE_AFTER_S` | integer | `600` | Seconds without a scheduler heartbeat after which the worker and beat processes exit so the platform restarts them. 0 or less disables the watchdog. |
| `BEAT_WATCHDOG_INTERVAL_S` | integer | `60` | Seconds between the watchdog's heartbeat checks. |

## Sign-in: Azure AD

| Variable | Type | Default | What it does |
|---|---|---|---|
| `AZURE_TENANT_ID` | string | *unset* | Entra ID tenant for Azure AD sign-in. With `AZURE_API_CLIENT_ID` it turns Azure AD sign-in on; cannot be combined with generic OIDC. |
| `AZURE_API_CLIENT_ID` | string | *unset* | Client id of the API app registration; tokens must be issued for it. |
| `AZURE_SPA_CLIENT_ID` | string | *unset* | Client id of the SPA app registration the browser signs in with. |
| `AZURE_API_SCOPE` | string | `user_impersonation` | Delegated scope the API app registration exposes and every token must carry. |
| `AZURE_ALLOW_GUEST_USERS` | boolean | `false` | Admit guest (B2B) identities from other tenants. |

## Sign-in: generic OIDC

| Variable | Type | Default | What it does |
|---|---|---|---|
| `OIDC_ISSUER` | string | *unset* | Issuer URL of any standards-compliant OIDC provider (Cognito, Okta, Keycloak and others). Required with `OIDC_AUDIENCE`; cannot be combined with Azure AD. |
| `OIDC_AUDIENCE` | string | *unset* | Audience tokens must carry, usually the SPA client id. Required with `OIDC_ISSUER`. |
| `OIDC_ALLOWED_EMAILS` | string | *empty* | Comma-separated addresses allowed to sign in through OIDC. With both allowlists empty, every identity the issuer vouches for is admitted. |
| `OIDC_ALLOWED_DOMAINS` | string | *empty* | Comma-separated email domains allowed to sign in through OIDC (a leading `@` is accepted). |
| `AUTH_OIDC_DEFAULT_ROLE` | `member` \| `viewer` | `member` | Workspace role a new Azure AD or OIDC user starts with. |

## Sign-in: dev bypass

| Variable | Type | Default | What it does |
|---|---|---|---|
| `AUTH_DEV_BYPASS` | boolean | `false` | Sign everyone in as a local admin with no credential. For contributors only: refused outside `ENVIRONMENT=dev` and beside any real sign-in mode. |

## Public surface

| Variable | Type | Default | What it does |
|---|---|---|---|
| `CORS_ALLOW_ORIGINS` | string | *empty* | Comma-separated browser origins allowed to call the API cross-origin. Empty allows none; the bundled frontend is same-origin and needs none. |
| `PUBLIC_BASE_URL` | string | *empty* | The deployment's public URL (scheme and host, no trailing slash), used for links in alerts and the webhook URLs the app displays. |

## Rate limiting

| Variable | Type | Default | What it does |
|---|---|---|---|
| `RATE_LIMIT_ENABLED` | boolean | `true` | Throttle every public endpoint in fixed 60-second windows. |
| `RATE_LIMIT_AUTHENTICATED_PER_MINUTE` | integer | `300` | Requests per minute for one bearer token. |
| `RATE_LIMIT_UNAUTHENTICATED_PER_MINUTE` | integer | `120` | Requests per minute for one client address with no bearer token. |
| `RATE_LIMIT_WEBHOOK_PER_MINUTE` | integer | `120` | Orchestration webhook calls per minute for one provider from one client address. |
| `RATE_LIMIT_WEBHOOK_IP_PER_MINUTE` | integer | `240` | Orchestration webhook calls per minute from one client address, across every provider. |
| `RATE_LIMIT_AUTH_PER_MINUTE` | integer | `10` | Sign-in requests (`/api/v1/auth/*`) per minute from one client address, counted before any token is looked at. |
| `RATE_LIMIT_LLM_PER_MINUTE` | integer | `10` | LLM requests per minute for one user; each is an outbound model call. |
| `RATE_LIMIT_LLM_IP_PER_MINUTE` | integer | `30` | LLM requests per minute from one client address, across every user. |
| `RATE_LIMIT_IP_PER_MINUTE` | integer | `1200` | Requests per minute from one client address, across every token it uses. |
| `RATE_LIMIT_TELEMETRY_PER_MINUTE` | integer | `60` | Browser usage-event reports per minute for one user. |
| `RATE_LIMIT_XFF_TRUSTED_HOPS` | integer | `1` | Proxies in front of the API that append to `X-Forwarded-For`; the client address is read that many entries from the right. |
| `RATE_LIMIT_IPV4_PREFIX` | integer (≥ 8, ≤ 32) | `24` | IPv4 prefix length the per-address limits group by, so a rotating proxy pool shares one bucket. 32 counts each address alone. |
| `RATE_LIMIT_IPV6_PREFIX` | integer (≥ 32, ≤ 128) | `64` | IPv6 prefix length the per-address limits group by. 128 counts each address alone. |

## Run size caps

| Variable | Type | Default | What it does |
|---|---|---|---|
| `RUN_MAX_SCAN_BYTES` | integer (≥ 0) | `134217728` | Largest flat-file read (bytes) one run may load, checked before the read; a larger run fails fast. 0 disables. |
| `RUN_MAX_SCAN_ROWS` | integer (≥ 0) | `1500000` | Most rows one run may load into memory, checked before the read. 0 disables. |
| `RUN_MAX_SCAN_ROWS_ICEBERG` | integer (≥ 0) | *unset* | Iceberg's own row cap. Unset, it is twice `RUN_MAX_SCAN_ROWS`, so lowering or disabling the shared cap moves it too. 0 disables. |
| `RUN_MAX_FRAME_BYTES` | integer (≥ 0) | `1342177280` | Largest in-memory frame (estimated bytes, rows times per-column cost) a Unity Catalog frame read or an Iceberg read may build. 0 disables. |
| `GX_CONTEXT_WAIT_SECONDS` | number (> 0) | `30.0` | Seconds a dry-run waits for another validation in the same process to finish before answering 503. |

## Worker memory admission

| Variable | Type | Default | What it does |
|---|---|---|---|
| `RUN_ADMISSION_BUDGET_BYTES` | integer (≥ 0) | `1073741824` | Memory budget (bytes) shared by the runs in flight on one worker container; a run that would exceed it waits. 0 disables admission. |
| `RUN_ADMISSION_EXPANSION_CSV` | number (> 0) | `8.0` | Worker memory per stored byte of CSV, used to price a flat-file run against the budget. |
| `RUN_ADMISSION_EXPANSION_PARQUET` | number (> 0) | `9.0` | Worker memory per stored byte of Parquet. |
| `RUN_ADMISSION_EXPANSION_JSON` | number (> 0) | `6.5` | Worker memory per stored byte of JSON. |
| `RUN_ADMISSION_EXPANSION_DEFAULT` | number (> 0) | `9.0` | Worker memory per stored byte of any other format. |
| `RUN_ADMISSION_ROW_BYTES` | integer (> 0) | `4096` | Worker memory per row of a sampled flat-file read. |
| `RUN_ADMISSION_COMPARISON_ROW_BYTES` | integer (> 0) | `2048` | Worker memory per row of each side of a comparison check. |
| `RUN_ADMISSION_LEASE_SECONDS` | integer (> 0) | `1800` | Seconds a run's memory reservation lasts if its process dies without releasing it. |
| `RUN_ADMISSION_MAX_WAIT_SECONDS` | integer (≥ 0) | `600` | Seconds a run waits for budget before it fails. Keep it well under `STUCK_RUN_THRESHOLD_MINUTES`. |
| `RUN_ADMISSION_RETRY_SECONDS` | integer (> 0) | `15` | Seconds between a waiting run's attempts to reserve budget. |

## Datasource queries

| Variable | Type | Default | What it does |
|---|---|---|---|
| `UC_SQL_PUSHDOWN` | boolean | `true` | Run Unity Catalog checks as SQL on the warehouse. False reads the table into the worker instead. |
| `DATASOURCE_QUERY_TIMEOUT_S` | integer (≥ 1, ≤ 86400) | `1800` | Longest one query to a SQL datasource may run (seconds), applied through each engine's own mechanism. A lower limit the database user already has is kept, except on Redshift. |
| `COMPARISON_MAX_ROWS` | integer | `100000` | Most rows each side of a comparison check may have; a larger side fails the check rather than diffing a truncated table. |

## Batch-target preview

| Variable | Type | Default | What it does |
|---|---|---|---|
| `BATCH_PREVIEW_MAX_OBJECTS` | integer (≥ 1) | `2000` | Most objects the batch-target preview lists before it stops and reports a truncated result. |
| `BATCH_PREVIEW_MAX_SECONDS` | number (> 0, ≤ 60) | `3.0` | Longest the batch-target preview lists for, in seconds. |

## Admins and MCP

| Variable | Type | Default | What it does |
|---|---|---|---|
| `WORKSPACE_ADMIN_EMAILS` | string | *empty* | Comma-separated sign-in emails that are always workspace admins, matched case-insensitively. |
| `MCP_ALLOWED_HOSTS` | string | *empty* | Comma-separated `Host` values the `/mcp` endpoint accepts (`*.` wildcards allowed). Empty accepts `*.azurecontainerapps.io`, `api`, `localhost` and `127.0.0.1`. |

## Secret store

| Variable | Type | Default | What it does |
|---|---|---|---|
| `SECRET_STORE` | `env` \| `openbao` \| `redis` \| `azure_key_vault` \| `aws_secrets_manager` | `env` | Where connection credentials and webhook keys are kept. `env` reads them from environment variables and suits local development only. `redis` was removed and refuses to boot. |
| `AZURE_KEY_VAULT_URL` | string | *unset* | Vault URL. Required with `SECRET_STORE=azure_key_vault`. |
| `AWS_SECRETS_MANAGER_PREFIX` | string | `dataq/` | Name prefix for DataQ's secrets in AWS Secrets Manager; must not be empty. Region and credentials come from the task's IAM role. |
| `OPENBAO_ADDR` | string | *unset* | OpenBao or Vault address (`http://` or `https://`). Required with `SECRET_STORE=openbao`. |
| `OPENBAO_TOKEN` | string | *unset* | OpenBao token. A secret: inject it from your platform. Required with `openbao` unless AppRole is set. |
| `OPENBAO_MOUNT` | string | `secret` | KV v2 mount point. Must not be empty. |
| `OPENBAO_ROLE_ID` | string | *unset* | AppRole role id. Set with `OPENBAO_SECRET_ID` to authenticate by AppRole instead of a token. |
| `OPENBAO_SECRET_ID` | string | *unset* | AppRole secret id. A secret. Set with `OPENBAO_ROLE_ID`. |
| `OPENBAO_CA_BUNDLE` | string | *unset* | PEM CA bundle for an `https://` vault whose certificate chains to a private CA. Unset uses the system trust store. The file must exist. |

## Orchestration webhooks

| Variable | Type | Default | What it does |
|---|---|---|---|
| `ADF_WEBHOOK_SECRET_NAME` | string | `adf-webhook-secret` | Secret-store key of the Azure Data Factory webhook token. |
| `AIRFLOW_WEBHOOK_SECRET_NAME` | string | `airflow-webhook-secret` | Secret-store key of the Airflow callback HMAC key. |
| `DBT_WEBHOOK_SECRET_NAME` | string | `dbt-webhook-secret` | Secret-store key of the dbt callback HMAC key. |
| `WEBHOOK_SECRET_GRACE_MINUTES` | integer | `15` | Minutes a regenerated webhook secret's previous value keeps working, so updating the provider is not a race. 0 revokes it at once. |
| `ORCHESTRATION_ALERT_MAX_AGE_MINUTES` | integer (≥ 1) | `60` | An alert webhook dated older than this, or in the future, is acknowledged but starts no poll (replay protection). The regular poll still finds the run. |

## Alerts: Teams and Slack

| Variable | Type | Default | What it does |
|---|---|---|---|
| `TEAMS_WEBHOOK_SECRET_NAME` | string | *unset* | Secret-store key of the workspace's Microsoft Teams webhook URL. |
| `TEAMS_WEBHOOK_ALLOWED_HOSTS` | string | `webhook.office.com,logic.azure.com` | Comma-separated host suffixes a Teams webhook URL may point at; any other host is refused. |
| `SLACK_WEBHOOK_SECRET_NAME` | string | *unset* | Secret-store key of the workspace's Slack webhook URL. |
| `SLACK_WEBHOOK_ALLOWED_HOSTS` | string | `hooks.slack.com` | Comma-separated host suffixes a Slack webhook URL may point at. |

## Alerts: email

| Variable | Type | Default | What it does |
|---|---|---|---|
| `EMAIL_SMTP_HOST` | string | `smtp.gmail.com` | SMTP relay for alert email. The mailer sends once `EMAIL_USERNAME` and `EMAIL_PASSWORD_SECRET_NAME` are set; a suite's recipients come from the suite, a linked email channel or `EMAIL_TO`. |
| `EMAIL_SMTP_PORT` | integer | `587` | SMTP port for alert email. |
| `EMAIL_USERNAME` | string | *unset* | SMTP user for alert email. |
| `EMAIL_FROM` | string | *unset* | Sender address for alert email. Unset uses `EMAIL_USERNAME`. |
| `EMAIL_TO` | string | *empty* | Comma-separated workspace recipients: alert email for a suite with no recipients of its own, and connection-health email, which goes only here. Empty, a suite needs its own recipients or a linked email channel. |
| `EMAIL_PASSWORD_SECRET_NAME` | string | *unset* | Secret-store key of the alert mailer's SMTP password. |

## Sign-in: email OTP

| Variable | Type | Default | What it does |
|---|---|---|---|
| `AUTH_EMAIL_SMTP_HOST` | string | *unset* | SMTP relay that sends sign-in codes. Separate from the alert mailer. Email OTP sign-in is on when this block is complete and an allowlist is set; a half-set block refuses to boot. |
| `AUTH_EMAIL_SMTP_PORT` | integer | `587` | SMTP port for sign-in codes. Blank means the default. |
| `AUTH_EMAIL_USERNAME` | string | *unset* | SMTP user for sign-in codes. |
| `AUTH_EMAIL_FROM` | string | *unset* | Sender address of sign-in codes. |
| `AUTH_EMAIL_PASSWORD_SECRET_NAME` | string | *unset* | Secret-store key of the sign-in mailer's SMTP password. |
| `AUTH_EMAIL_TIMEOUT_SECONDS` | number (> 0, ≤ 60) | `5.0` | Seconds the sign-in mailer waits on the relay before failing. |
| `AUTH_EMAIL_TLS_MODE` | `starttls` \| `implicit` \| `none` | `starttls` | TLS for the sign-in mailer: `starttls` (port 587), `implicit` (SMTPS, port 465) or `none` (plaintext, a deliberate downgrade). Blank means the default. |
| `AUTH_EMAIL_CA_BUNDLE` | string | *unset* | PEM CA bundle for a relay whose certificate chains to a private CA. Unset uses the system trust store. The file must exist. |
| `ADMIN_EMAIL_PREFLIGHT_PER_10MIN` | integer (≥ 0) | `3` | Mailer tests one admin may send per 10 minutes; each opens a real SMTP connection. |
| `AUTH_OTP_ALLOWED_EMAILS` | string | *empty* | Comma-separated addresses that may sign up with a code. There is no open registration: with both allowlists empty, OTP sign-in refuses to boot. |
| `AUTH_OTP_ALLOWED_DOMAINS` | string | *empty* | Comma-separated email domains that may sign up with a code (a leading `@` is accepted). |
| `AUTH_OTP_DEFAULT_ROLE` | `member` \| `viewer` | `member` | Workspace role a new OTP user starts with. |
| `AUTH_SESSION_TTL_HOURS` | integer (≥ 1, ≤ 720) | `24` | Hours a browser sign-in session lasts. There is no refresh: the user signs in again. |
| `AUTH_SESSION_COOKIE_SECURE` | boolean | *unset* | Set `Secure` on the session cookie. Unset or blank infers it from `X-Forwarded-Proto` or the request scheme. |
| `AUTH_OTP_REQUEST_PER_EMAIL_PER_10MIN` | integer (≥ 0) | `3` | Codes one email address may request per 10 minutes. |
| `AUTH_OTP_REQUEST_MIN_SECONDS` | number (≥ 0, ≤ 30) | `1.0` | Least time a code request takes to answer, so its timing does not reveal whether an address is allowed. |
| `AUTH_OTP_VERIFY_MIN_SECONDS` | number (≥ 0, ≤ 30) | `0.5` | Least time a code check takes to answer, for the same reason. |

## Orchestration polling

| Variable | Type | Default | What it does |
|---|---|---|---|
| `ORCHESTRATION_POLL_FAILURE_ALERT_THRESHOLD` | integer | `3` | Consecutive failed polls of one orchestration provider before an alert; it fires once, when the count is crossed. 0 turns the alert off (the health badge remains). |

## Snowflake probe

| Variable | Type | Default | What it does |
|---|---|---|---|
| `PROBE_SNOWFLAKE_ACCOUNT` | string | *unset* | Snowflake account for the probe endpoint (`POST /api/v1/_probe/snowflake-suite`), which seeds a probe connection and suite and runs it. Every probe setting is optional; unset, the run fails softly. |
| `PROBE_SNOWFLAKE_USER` | string | *unset* | Snowflake user for the probe connection. |
| `PROBE_SNOWFLAKE_DATABASE` | string | *unset* | Database the probe reads. |
| `PROBE_SNOWFLAKE_SCHEMA` | string | *unset* | Schema the probe reads. |
| `PROBE_SNOWFLAKE_WAREHOUSE` | string | *unset* | Warehouse the probe runs on. |
| `PROBE_SNOWFLAKE_ROLE` | string | *unset* | Role the probe connects as. |
| `PROBE_SNOWFLAKE_TABLE` | string | *unset* | Table the probe checks. |
| `PROBE_SNOWFLAKE_SECRET_REF` | string | *unset* | Secret-store key of the probe connection's credential. |

---

*Generated by `backend/scripts/export_docs_reference.py` from the `Settings` docstrings in `backend/app/core/config.py` — edit those, not this page.*
