# DataQ — deploy runbook

The operator runbook for running DataQ on **Azure Container Apps** or **AWS ECS Fargate**.
Both clouds are supported at the same level: each has a reference OpenTofu stack
([`terraform/azure/`](terraform/azure/), [`terraform/aws/`](terraform/aws/) —
[ADR 0024](../docs/site/adr/0024-app-deployment-infrastructure.md)) and a manual deploy
workflow ([`deploy.yml`](../.github/workflows/deploy.yml),
[`deploy-aws.yml`](../.github/workflows/deploy-aws.yml)). No app code differs between them;
cloud identity sits behind the app's seams (ADR 0010/0013).

Read it with:

- [Deployment](../docs/site/operate/deployment.md) — topology, the deploy sequence, and how
  Azure, AWS and the local stack differ. Not repeated here.
- [Upgrade, back up & roll back](../docs/site/operate/backup-restore-upgrade.md) — backups,
  upgrades, image and restore rollbacks.
- [Install on Kubernetes (Helm)](../docs/site/operate/kubernetes.md) — the chart in
  [`helm/dataq/`](helm/dataq/), for your own cluster.
- The stack runbooks, [`terraform/azure/README.md`](terraform/azure/README.md) and
  [`terraform/aws/README.md`](terraform/aws/README.md) — what each stack creates, how to apply
  it, state encryption, and wiring its outputs into the workflow.

This file holds what those do not: the production settings checklist, Azure provisioning, the
GitHub configuration the workflows read, the release, pre-deploy and post-deploy checklists,
and the operational procedures.

## Before you deploy: production prerequisites

### 1. What you must change (never ship the eval/dev defaults)

The prebuilt-image stack ([Install](../docs/site/get-started/install.md)) is an evaluation
setup: email OTP against a bundled Mailpit inbox, a trust-auth database, loopback-only ports.
Production changes the settings below. Every backend key, with its default, is in
[`.env.app.example`](../.env.app.example); the production values are in
[`deploy/.env.app.prod.example`](.env.app.prod.example); infrastructure inputs are in each
stack's `variables.tf`. Both reference stacks already set the cloud-specific values.

| Setting | Eval default | Production |
|---|---|---|
| `ENVIRONMENT` | `dev` | `prod` (both stacks' default). Hides `/docs`, `/redoc` and `/openapi.json` on the api. |
| `AZURE_TENANT_ID` / `AZURE_API_CLIENT_ID` / `AZURE_SPA_CLIENT_ID` | empty | Entra ID sign-in: your tenant and the two app registrations (API + SPA) the Azure stack creates. **Or** `OIDC_ISSUER` + `OIDC_AUDIENCE` (the SPA client id) for any other standards-compliant issuer — the AWS stack's Cognito pool, Okta, Keycloak. The two are mutually exclusive, and the OIDC pair is required together; either mistake refuses to boot. Email OTP (below) can run beside either, or alone. |
| `OIDC_ALLOWED_EMAILS` / `OIDC_ALLOWED_DOMAINS` | empty | who may hold an account on the generic-OIDC path. Empty means anyone the issuer mints a token for, so the IdP's registration policy becomes yours; that state logs `auth_oidc_no_signup_allowlist` at WARNING on every boot. Checked on every request, so removing an address revokes the account. |
| **Frontend auth config** | `DATAQ_AUTH_MODE=otp` (the compose stacks) | the same image, configured at start from env (ADR 0028; no rebuild — nginx serves `/config.js` from it, see [frontend/Dockerfile](../frontend/Dockerfile)): `DATAQ_AUTH_MODE=oidc` + `DATAQ_AUTH_AUTHORITY` / `DATAQ_AUTH_CLIENT_ID` / `DATAQ_AUTH_API_SCOPE`. `DATAQ_AUTH_SCOPE` **replaces** the requested scope string for an IdP with another vocabulary (Cognito rejects `offline_access`: set `openid email profile`). `DATAQ_AUTH_LOGOUT_STYLE=cognito` selects Cognito's non-standard `/logout`; unset is standard RP-initiated logout. `DATAQ_ORIGIN_SECRET` makes nginx answer 403 to any request without a matching `X-DataQ-Origin-Secret` header, which a fronting CDN adds (CloudFront on AWS): **alphanumeric only**, empty leaves the guard open, and the load-balancer health check must probe the exempt `/_alb-health`. The CSP, HSTS and TLS variables are in [Deployment → Hardening options](../docs/site/operate/deployment.md#hardening-options). |
| `SECRET_STORE` | `openbao` | **`azure_key_vault`** + `AZURE_KEY_VAULT_URL` + `AZURE_CLIENT_ID` (the user-assigned identity's client id; without it `DefaultAzureCredential` cannot pick the identity and every read fails). The identity needs get, list and set on secrets, because the api writes connection credentials at runtime. On AWS, **`aws_secrets_manager`** + `AWS_SECRETS_MANAGER_PREFIX`, through the task role. A self-hosted OpenBao/Vault should use AppRole (`OPENBAO_ROLE_ID` / `OPENBAO_SECRET_ID`), not a static token. |
| `DATABASE_URL` / `REDIS_URL` | local, passwordless | real credentials, injected as platform secrets (Container Apps secrets, ECS `valueFrom`), never plain env values. A `rediss://` URL without `ssl_cert_reqs` gets `ssl_cert_reqs=required`; an explicit value, even a weaker one, is kept. |
| `CORS_ALLOW_ORIGINS` | empty | keep empty: the frontend proxies `/api` same-origin (ADR 0028). Set the SPA origin only if you serve it from a different origin. |
| `PUBLIC_BASE_URL` | empty | the public frontend origin (both stacks set it). Used in the webhook URLs **Admin → Integrations** shows and in the "View run" links in alerts; unset, the webhook URLs use the request host and alerts omit the link. |
| `MCP_ALLOWED_HOSTS` | empty (`*.azurecontainerapps.io`, `api`, `localhost`, `127.0.0.1`) | the `Host` values `/mcp` accepts. Set it when your proxy forwards another upstream `Host`, or `/mcp` answers `421`. |
| `WORKSPACE_ADMIN_EMAILS` | empty | a **minimal** bootstrap list: a listed address becomes an admin at its next sign-in. Admins read every suite's failing-row samples (see [Operational notes](#operational-notes)). Leave it empty once an admin exists in-app; removing an address never demotes. |
| `RATE_LIMIT_ENABLED` | `true` | keep **`true`** — the fixed-window throttle on REST, the webhooks and `/mcp` (ADR 0035). It fails open: a Redis outage disables it, logged. |
| `RATE_LIMIT_AUTHENTICATED_PER_MINUTE` / `RATE_LIMIT_UNAUTHENTICATED_PER_MINUTE` / `RATE_LIMIT_WEBHOOK_PER_MINUTE` | `300` / `120` / `120` | per `sha256(bearer)` for authenticated traffic, per client IP otherwise. The webhook cap applies per provider and IP, so adf, airflow and dbt each get a bucket. **Tighten `RATE_LIMIT_WEBHOOK_PER_MINUTE`** to your orchestrator's real callback rate. |
| `RATE_LIMIT_WEBHOOK_IP_PER_MINUTE` / `RATE_LIMIT_IP_PER_MINUTE` | `240` / `1200` | per-IP ceilings across all of one IP's webhook buckets and all of its bearer buckets, so rotating providers or tokens cannot multiply the budget. |
| `RATE_LIMIT_AUTH_PER_MINUTE` | `10` | per-IP cap on `/api/v1/auth/*`, checked before the bearer branch. It is the backstop; `AUTH_OTP_REQUEST_PER_EMAIL_PER_10MIN` bounds each mailbox. Per-IP buckets group by `RATE_LIMIT_IPV4_PREFIX` (/24), so a whole office behind one NAT egress shares these 10 requests: **raise this** (30–60) for such users rather than narrowing the prefix to /32, which would weaken the webhook and unauthenticated classes too. |
| `RATE_LIMIT_LLM_PER_MINUTE` / `RATE_LIMIT_LLM_IP_PER_MINUTE` | `10` / `30` | per-principal and per-IP caps on LLM feature mutations under `/api/v1/llm/` and the admin `POST /api/v1/admin/llm/test` (ADR 0042) — each one is a model call the workspace pays for. Polling `GET /api/v1/llm/invocations/*` stays in the ordinary authenticated class. |
| `RATE_LIMIT_IPV4_PREFIX` / `RATE_LIMIT_IPV6_PREFIX` | `24` / `64` | per-IP buckets key on this prefix, so a rotating pool inside one allocation shares a bucket. `/32` / `/128` turn grouping off (a CGNAT-heavy user base may want that). |
| `RATE_LIMIT_XFF_TRUSTED_HOPS` | `1` | how many trusted proxies append `X-Forwarded-For`; the client is that many entries from the right. `1` for compose; `3` on both reference stacks (set by the IaC). A shorter chain falls back to the socket peer. |
| `AUTH_EMAIL_SMTP_HOST` / `_PORT` / `_USERNAME` / `_FROM` / `_PASSWORD_SECRET_NAME` | unset | email OTP sign-in (ADR 0032), for a deployment with no IdP or beside one. Set all four (the port defaults to 587); the password is read from the SecretStore **by name**. Separate from the `EMAIL_*` alert mailer, so a broken alert channel cannot block sign-in. **A partial block refuses to boot**, naming what is missing. The worker sends the codes (on the `llm` queue), so OTP sign-in needs a running worker. Under OTP, `/mcp` accepts **only** personal access tokens (`dq_live_…`). Check the relay with the admin pre-flight, `POST /api/v1/admin/auth-email/test`: it mails the calling admin and names the failing stage (`connect` / `tls` / `auth` / `send`) in `error.detail.stage`. |
| `AUTH_EMAIL_TLS_MODE` | `starttls` | `starttls` upgrades a plain connection on 587; **`implicit`** is SMTPS on 465; **`none`** is a deliberate plaintext downgrade — code and SMTP password cross the wire unencrypted — for a same-host relay or a throwaway rig only, and every send logs `otp_smtp_tls_disabled`. There is no skip-verification option: use `AUTH_EMAIL_CA_BUNDLE`. |
| `AUTH_EMAIL_CA_BUNDLE` | unset | a PEM file of the CA(s) the OTP mailer trusts **instead of** the system store, for a relay behind a private CA. It applies to the mailer's own connection only; `SSL_CERT_FILE` would change every TLS client in the process. A path naming no file refuses to boot. |
| `ADMIN_EMAIL_PREFLIGHT_PER_10MIN` | `3` | per-admin cap on the pre-flight endpoint. Each call opens a real connection to your relay, and a scripted admin token could otherwise get your sending account throttled — taking sign-in down with it. Over the cap is a `429` (`preflight_rate_limited`, `detail.retry_after_seconds`). Counts before the send; fails open if Redis is down. `0` drops back to the 300/min class. |
| `AUTH_OTP_ALLOWED_EMAILS` / `AUTH_OTP_ALLOWED_DOMAINS` | unset | the **mandatory** signup allowlist: there is no open registration, because DataQ holds failing-row samples. The mailer block without an entry refuses to boot. Bootstrap: your own address here **and** in `WORKSPACE_ADMIN_EMAILS`. |
| `AUTH_OTP_DEFAULT_ROLE` / `AUTH_OIDC_DEFAULT_ROLE` | `member` | the role a new OTP or OIDC user lands on: `member` or `viewer`. Set `viewer` when an allowlisted domain should not mean "may author suites". Seeds the first sign-in only. |
| `AUTH_SESSION_TTL_HOURS` | `24` | the OTP session cookie's fixed lifetime (1–720), with no refresh token: signing in again is the refresh. Expiry and logout are enforced on every request. |
| `AUTH_SESSION_COOKIE_SECURE` | unset (inferred) | unset infers `Secure` from `X-Forwarded-Proto`, which is only as good as the proxy: the reference nginx forwards the edge's scheme, falling back to its own on a direct connection. Behind your own proxy, check that — or set `true`, which is right on any HTTPS deployment and stops reading the header. `true` on plain-HTTP dev breaks sign-in silently (the browser stores the cookie and never sends it). |
| `AUTH_OTP_REQUEST_PER_EMAIL_PER_10MIN` | `3` | per-mailbox cap on code requests. **Active even with `RATE_LIMIT_ENABLED=false`.** A throttled request gets the same `ok` as a sent one, so the response never reveals which addresses are allowlisted. Fails open if Redis is down. |
| `AUTH_OTP_REQUEST_MIN_SECONDS` / `AUTH_OTP_VERIFY_MIN_SECONDS` | `1.0` / `0.5` | minimum response times for `otp/request` and for a rejected `otp/verify`, so timing does not separate an eligible address (DB writes, a queued send) or one with a live code from the rest. The not-configured `503` and a successful verify are not padded. `0` turns a floor off and reopens that timing channel. |
| **Frontend OTP mode** | `DATAQ_AUTH_MODE=otp` (already the eval default, #1150) | set `DATAQ_AUTH_MODE=otp` **together with** the backend block above — these are **two coordinated selectors** (ADR 0032 decision 2) and neither can infer the other. Backend OTP on + frontend on `oidc` ⇒ the SPA shows an OIDC flow against an IdP that is not configured; frontend `otp` + backend off ⇒ the code form 503s. |
| `COMPARISON_MAX_ROWS` | `100000` | default per-side row cap for `comparison` checks (ADR 0015) — both sides materialize in worker memory for the diff, so this is a memory guardrail; over-cap runs **fail fast** (never a silently truncated diff). A check's `config.max_rows` overrides it. |
| `RUN_MAX_SCAN_BYTES` | `134217728` (128 MiB) | scale-aware execution ([#595](https://github.com/TheurgicDuke771/DataQ/issues/595)) — hard cap on the size of a **flat file** a run may materialize. Checked by a one-call size probe *before* the download, so an over-cap target ends the run `failed` with a message naming the file, both numbers and this knob — instead of the kernel SIGKILLing the Celery child and the run sitting `running` until the stuck-run reaper ([#755](https://github.com/TheurgicDuke771/DataQ/issues/755)). Measured expansion is ~8–9× object bytes → worker RSS, so 128 MiB lands a full read near 1.2–1.3 GiB on the 2 GiB worker (`docs/site/architecture/perf-baseline.md`, "The caps, and why they are where they are"). **Raise it only with the worker's memory limit in hand**; `0` disables the cap *and* the probe. Bypassed — deliberately — when the suite's run target declares `sampling`, because a sampled read is bounded by the sample. **A second, narrower meaning as of #2000:** it also caps the CSV bounded-head-read's growing window (the column profiler, and a sampled run's own CSV head read) — a target sample that can't be reached within this many bytes raises a classified error rather than growing the window past the cap toward the object's own size. `0` disables that check too. **Since #2011 it bounds the fetch, not only the decision to grow:** no window is requested larger than the cap, so a cap that is not a whole number of doublings of 1 MiB (128 MiB is; `100000000` is not) no longer lets a read overshoot it and finish at EOF — set it to a power-of-two multiple of 1 MiB to keep every byte of the budget usable. Deliberately reuses this setting rather than adding a second one; raising it for a wide-row CSV widens both meanings at once. |
| `RUN_MAX_SCAN_ROWS` | `1500000` | the same guardrail for **Unity Catalog's DataFrame lane** (`UC_SQL_PUSHDOWN=false`, sampled suites, `to_be_of_type`), where a `COUNT(*)` is exact and free so the cap is in rows. The SQL-pushdown lane never materialises rows, so the cap does not apply there. Sits between the 1M rung that passed and the 2M rung that OOM-killed the child. Also bounds a declared **sample** (flat file, Unity Catalog or Iceberg) — a sample bigger than this is refused on its own terms. `0` disables the cap and the count probe. Neither cap applies to Snowflake, which pushes every expectation down as SQL and never materializes rows. |
| `RUN_MAX_FRAME_BYTES` | `1342177280` (1.25 GiB) | the **width-aware** guardrail for Unity Catalog's DataFrame lane **and the Iceberg snapshot read**. The row cap is width-blind: a 16-column table costs more than twice an 8-integer one, so a row count under the 1.5M row cap could still OOM-kill a 2 GiB worker. Before reading, the runner reflects the column types and samples the text columns' lengths from 1,000 rows (two cheap warehouse queries), then refuses a frame (or a declared sample) whose estimated memory exceeds this. The per-type costs are measured on the 2 GiB rig (`docs/site/architecture/perf-baseline.md`, "Width and the frame cap") and are deliberately never under: 1.1–1.6x the measured peak across the measured views. Admission runs the same two probes (plus the row count) and reserves rows × estimated bytes per row, or nothing for a frame this cap would refuse. `0` disables it (the row cap still applies); with both caps at `0` there is no count probe at all. **On Iceberg** the read is priced with the Iceberg admission estimate (140 MiB + planned rows × the per-row cost of the Arrow schema, its text columns sampled from a few data files chosen by size and by the manifests' column bounds) and refused before `to_arrow()` when that exceeds this cap. A sampled Iceberg read is priced as the sample's rows plus the largest data file's rows, the most it holds at once. The same setting serves both lanes because both bound the read's peak over the process baseline. Only the full read is capped by width: the freshness, volume and aggregate fallbacks read one column or count rows, and stay under the row cap alone. The estimate over-prices dictionary-encoded text (up to ~1.9×), so a low-cardinality wide-text table measured to fit can be refused; raise this deliberately, with the worker's limit in hand, if that is your data. Admission reserves nothing for an expectation suite this cap refuses. `0` disables it on Iceberg too. |
| `RUN_MAX_SCAN_ROWS_ICEBERG` | *(unset — 2 × `RUN_MAX_SCAN_ROWS`, i.e. `3000000` at the default; the ratio is measured, see the perf baseline. Leave it unset, not empty: an empty value fails startup validation.)* | the same row guardrail for the **Iceberg** runner, which materialises the whole current snapshot (`scan().to_arrow()`) for both its expectations and its freshness scan-fallback. Probed by planning the scan's files and summing their manifest record counts — never a data read. (Deliberately **not** `scan().count()`: pyiceberg counts a merge-on-read task by materialising it, so counting to decide whether to materialise would perform the very read being refused.) On a table with unmerged row-level deletes the probe therefore over-counts, which is the correct direction — deleted rows are read before the deletes are applied, so they cost their memory too. Iceberg has its **own knob** because its measured ceiling is not Unity Catalog's — UC passed 1M and OOM-killed at 2M, Iceberg passed 2M — so one shared number would refuse a rung Iceberg is measured to survive. Leave it unset to inherit; set it to the Iceberg-measured value. `0` disables the cap *and* the probe. A sampled Iceberg suite is not subject to it: the sample streams one data file at a time and is bounded by `RUN_MAX_SCAN_ROWS` and `RUN_MAX_FRAME_BYTES` instead, so the over-cap message advises sampling. Monitors are never sampled, so a monitor fallback over this cap still says "narrow the target". Width is bounded separately, by `RUN_MAX_FRAME_BYTES`. |
| `RUN_ADMISSION_BUDGET_BYTES` | `1073741824` (1 GiB) | the budget the two caps above do **not** provide: a per-**worker-container** ceiling on how much dataset its prefork children may hold *at once*, claimed in Redis before a run materialises anything and released when it finishes. `RUN_MAX_SCAN_BYTES` bounds one run; four overlapping 1M-row flat-file runs each passing it still wanted ~3.1 GiB against a 2 GiB worker (`docs/site/architecture/perf-baseline.md`). 1 GiB = `RUN_MAX_SCAN_BYTES` × the CSV expansion factor, so an at-the-cap CSV read takes the whole budget and runs beside pushdown work only, while the heavier cap-bounded shapes (Parquet at the cap, a batch target, the UC frame lane at its frame cap) estimate above the budget and therefore run alone — which is what their measured peaks want on a 2 GiB worker. A run that does not fit is **re-queued, never failed**, and reports `queued_reason: awaiting_worker_memory` on `/runs` and `/runs/{id}/progress` so a waiting run is not mistaken for a running one. Pushdown lanes (Snowflake, and Unity Catalog when every expectation pushes down) hold no dataset and bypass this for their own batch — but **not** for a `comparison` check, whose two sides materialise in the worker on any datasource and are estimated from the largest comparison check's row cap (its `max_rows`, else `COMPARISON_MAX_ROWS`). Sampled runs are estimated from the sample, not the object. **Fails open** — an unreachable Redis admits and logs `run_admission_store_unavailable`, per the ADR 0035 stance. `0` disables admission control completely. |
| `RUN_ADMISSION_EXPANSION_CSV` / `_PARQUET` / `_JSON` / `_DEFAULT` | `8.0` / `9.0` / `6.5` / `9.0` | measured store-bytes → worker-RSS expansion, used to turn the flat-file size probe into an estimate. The format is the one the run reads the file as, from its extension (`.pq` is Parquet; `.jsonl`/`.ndjson`/`.json` are JSON). JSON is lower per byte than CSV because JSON text is ~2.4× larger for the same rows. Raise them if your data is wider than the reference 6-column shape; the estimate is only ever used to decide whether to wait. |
| `RUN_ADMISSION_ROW_BYTES` | `4096` | bytes per row of a sampled flat-file read. Unity Catalog and Iceberg price rows by column type instead. Measured up to 3.3 KB a row for tables of 20 columns or fewer; raise it for wider tables (50 columns with text measured up to 6.8 KB). |
| `RUN_ADMISSION_COMPARISON_ROW_BYTES` | `2048` | bytes per side row of a comparison check, times each side's row cap (the check's `max_rows`, else `COMPARISON_MAX_ROWS`). Measured up to 1.5 KB for 20 columns and 3.2 KB for 50. |
| `RUN_ADMISSION_LEASE_SECONDS` | `1800` | how long a reservation survives without a release. An OOM `SIGKILL` never runs the release, so the **lease** — not the process — is what hands the budget back; set it above your longest expected run or a long run's own reservation expires under it. |
| `GX_CONTEXT_WAIT_SECONDS` | `30` | how long a check preview waits for another validation in the same API process before answering `503` ("try again"). GX keeps a process-wide context that a concurrent validation would replace mid-run, so one API process validates one check at a time; worker processes run one task each and never wait. |
| `RUN_ADMISSION_MAX_WAIT_SECONDS` | `600` | how long a run may be re-queued for memory before it proceeds anyway, logging `run_admission_timeout` at WARNING. Starving a run forever is worse than risking the read. **Keep it well under `STUCK_RUN_THRESHOLD_MINUTES`** (60 min) or the reaper will fail a run that is only waiting. `0` means never wait — the first refusal proceeds. |
| `RUN_ADMISSION_RETRY_SECONDS` | `15` | how often a deferred run re-attempts admission. |
| `DATASOURCE_QUERY_TIMEOUT_S` | `1800` | the wall-clock limit on **one query** DataQ sends a SQL datasource, applied through each engine's own mechanism: `statement_timeout` (PostgreSQL, Redshift), `max_execution_time` / `max_statement_time` (MySQL / MariaDB, picked per server), `query_max_run_time` (Trino, which includes time queued in a resource group), the query timeout (SQL Server), `job_timeout_ms` (BigQuery), `STATEMENT_TIMEOUT_IN_SECONDS` (Snowflake), `STATEMENT_TIMEOUT` (Unity Catalog / Databricks SQL), and a client-side poll limit that **cancels** the query (Athena). A query past it is cancelled and the check or run reports a timeout instead of holding a worker slot until the stuck-run reaper. A lower limit the datasource already gives DataQ's user (a PostgreSQL role or database setting, a MySQL global or MariaDB per-user limit, a Trino cluster limit, a Snowflake user or account setting, a Databricks warehouse or workspace setting) is kept; a Snowflake warehouse's own limit also still applies; on Redshift a lower per-user `statement_timeout` is not yet ([#2613](https://github.com/TheurgicDuke771/DataQ/issues/2613)). Keep it under `STUCK_RUN_THRESHOLD_MINUTES`. On Snowflake and Unity Catalog, a session that refuses the setting is logged (`query_limit_not_applied`) and runs without it. `1`–`86400`. |
| `STUCK_RUN_THRESHOLD_MINUTES` | `60` | the stuck-run reaper (every 10 minutes) fails a run still `queued` or `running` this long after it was created or started. Must exceed the longest plausible suite run. `<=0` disables it. |
| `STUCK_QUEUED_RUN_THRESHOLD_MINUTES` | `30` | a `queued` run that **no worker has picked up** is failed sooner, as lost with the broker ("the task queue no longer holds it"), once it is this old **and the broker holds no message at all**: every queue empty and nothing prefetched by a worker. Redis is non-persistent, so a restart between dispatch and pickup loses the task, and before this setting the run sat `queued` for up to `STUCK_RUN_THRESHOLD_MINUTES`. A run a worker holds is never failed this way: one deferred for memory (`queued_reason: awaiting_worker_memory`) or picked up and still connecting or reading its data (`queued_reason: starting`). While the broker holds messages a lost run cannot be told from one waiting behind busy workers, so it keeps the long threshold; an unreachable broker counts as holding messages. A task delivered after its run was failed does nothing. `<=0` disables it. |
| `UC_SQL_PUSHDOWN` | `true` | Unity Catalog runs the audited expectations on the SQL Warehouse, keeping worker memory flat. `false` routes them back through a pandas read — the rollback lane for a dialect problem. A suite with a declared sample always uses the sampled frame. |
| `BATCH_PREVIEW_MAX_OBJECTS` / `BATCH_PREVIEW_MAX_SECONDS` | `2000` / `3.0` | budgets for the suite editor's batch-target preview, which lists the store synchronously in an API thread. The first one hit ends the listing and the response says `truncated: true` with the count scanned. Runs use their own worker-side limit. |
| `APPLICATIONINSIGHTS_CONNECTION_STRING` | unset | Application Insights for spans and logs (OTel, ADR 0010); the Azure stack sets it. |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | unset | any OTLP/HTTP consumer for spans and logs (the AWS stack points it at the ADOT sidecar). Can be set beside Application Insights. |
| `TELEMETRY_SINK` / `TELEMETRY_FILE_PATH` | `off` / unset | product-usage telemetry (ADR 0050): `off`, `file` (JSON lines; the path is then required at boot) or `otlp`. Nothing is recorded until an admin also opts in under **Admin → Settings**. |
| `OPENLINEAGE_URL` | unset | OpenLineage emission (ADR 0034): unset emits nothing. Set it to a receiver (Marquez, DataHub's OpenLineage endpoint) and each suite run emits START and terminal RunEvents with DQ facets — 5 s timeout, fail-open, never sample rows. `OPENLINEAGE_DISABLED=true` forces it off. |
| `WAREHOUSE_LINEAGE_ENABLED` | `true` | the daily warehouse-lineage sweep. A principal without the Snowflake `ACCOUNT_USAGE` or Unity Catalog `system.access` grants degrades per connection. The **worker** reads it (beat only schedules the task); set `false` there to opt out. |
| `LINEAGE_PROVIDER` / `MARQUEZ_URL` | unset | **leave unset** unless you run a lineage server: neither reference stack sets them (ADR 0034). An unreachable `MARQUEZ_URL` leaves the pull failing softly, logged, with pruning skipped. Un-setting the provider purges its `source='marquez'` edges on the next daily pull (`lineage_pull_orphans_purged`); a misconfigured provider does not purge. |
| `ASSET_INVENTORY_MAX_TABLES` | `2000` | per-connection cap on the warehouse inventory sync, which is switched on per connection (ADR 0040). Unity Catalog needs `SELECT` on `system.information_schema`. A failing sync shows on the connection with a classified reason. |
| `POLL_STALENESS_ALERT_AFTER_S` | `1800` | the dead-poll alert: when no orchestration connection has been polled for this long, the **api** alerts the workspace channels, because it fires when the worker is too broken to alert. Set it on the api; the worker ignores it. `0` turns it off. |
| `key_vault_purge_protection` (OpenTofu var) | `false` | **`true`** for a hardened vault (irreversible). |

### 2. Access you need (Azure)

- **Azure subscription — Owner** (or Contributor plus User Access Administrator). The apply
  registers resource providers, creates role assignments (including the app identity's custom
  Key Vault role: get, list, set and delete on secrets, no purge) and writes Key Vault
  secrets. Use your own login; a service principal without Key Vault data-plane rights gets a
  403.
- **Resource providers.** The stack registers `Microsoft.KeyVault`, `microsoft.insights`,
  `Microsoft.Cache` and `Microsoft.Web` ([rp.tf](terraform/azure/rp.tf)). Register
  `Microsoft.App`, `Microsoft.DBforPostgreSQL` and `Microsoft.OperationalInsights` yourself if
  the subscription has never used them (`az provider register -n <namespace>`).
- **Entra ID** — rights to create app registrations (Application Administrator or equivalent):
  the stack creates the API and SPA registrations and the GitHub deploy registration, and
  pre-authorizes the SPA and the Azure CLI on the API scope. Grant admin consent if your tenant
  requires it.
- **GitHub repo admin** — to set the Actions [secrets and variables](#github-config-the-workflows-read),
  create the `production` environment, and give the repository write access to its GHCR
  packages. The packages must be **public**: Container Apps and ECS pull anonymously (ADR 0023).
- **Tooling** — **OpenTofu** (`tofu`, not Terraform) and the `az` CLI.

For AWS, the IAM, tooling and account prerequisites are in
[`terraform/aws/README.md`](terraform/aws/README.md#prerequisites).

### 3. Cloud prerequisites

- **Azure** — a subscription and a region with quota for one Container Apps environment, one
  PostgreSQL Flexible Server, Key Vault, Application Insights and Log Analytics. Redis runs as
  a Container App (`dataq-app-redis`), not Azure Cache for Redis. The stack creates the
  resource group, environment and server on an empty subscription; where a free or trial
  subscription already has them, set `create_shared_resources = false` to attach instead
  ([details](terraform/azure/README.md#using-existing-resources)).
- **AWS** — ECS Fargate (api, worker, beat, frontend, migrate task), RDS for PostgreSQL,
  ElastiCache for Redis, Secrets Manager, Cognito, CloudFront in front of an ALB, SES, and ADOT
  sidecars to X-Ray and CloudWatch. All of it comes from the stack:
  [`terraform/aws/README.md`](terraform/aws/README.md).
- **Anywhere else** — the Helm chart on any Kubernetes cluster. There is no reference stack for
  Google Cloud.

## Topology (Azure)

[Deployment → Topology](../docs/site/operate/deployment.md#topology) shows the generic shape.
The Azure stack's resource names, which the commands below use:

```
Browser ─► dataq-app-frontend (Container App: nginx SPA, external ingress :8080)
              │  /api/* + /mcp + /healthz proxied same-origin (no CORS)
              ▼
        Container Apps environment
          • dataq-app-api      (backend image, INTERNAL ingress :8000)
          • dataq-app-worker   (same image, `celery … worker -Q celery,llm`)
          • dataq-app-beat     (same image, `celery … beat` — the only scheduler, one replica)
          • dataq-app-migrate  (Container Apps job: `alembic upgrade head`)
          • dataq-app-redis    (Redis 7, internal TCP, password auth)
              │
              ├─► PostgreSQL Flexible Server  (DATABASE_URL)
              ├─► Key Vault                   (SECRET_STORE=azure_key_vault, managed identity)
              └─► Application Insights        (APPLICATIONINSIGHTS_CONNECTION_STRING)
        GHCR — ghcr.io/<owner>/dataq-{backend,frontend}:<tag>, public, pulled anonymously
```

The api, worker, beat and migrate job run the same [backend image](../backend/Dockerfile).
The frontend is one generic nginx image ([frontend/Dockerfile](../frontend/Dockerfile))
configured at start from env (ADR 0028); the same image serves the eval stack
(`DATAQ_AUTH_MODE=otp`) and production (`oidc`).

## One-time provisioning (Azure)

1. **Apply the stack** — [`terraform/azure/README.md`](terraform/azure/README.md#apply). It
   creates the apps, the job, Redis, Key Vault, the identity, telemetry and the app
   registrations above. On an existing Postgres server you create the `dataq_app` role and
   database first ([details](terraform/azure/README.md#using-existing-resources)).
2. **Identity.** The api, worker and beat share one user-assigned identity holding the custom
   Key Vault role. It must be able to **set** as well as get and list: the api writes
   connection credentials, and a read-only role breaks creating a connection with a secret.
3. **App env.** The stack sets the env on the api, worker and beat. To add a key, add it to
   `containerapps.tf` and apply (see [Operational notes](#operational-notes)). The complete
   key reference is [`.env.app.example`](../.env.app.example); the production values are in
   [`.env.app.prod.example`](.env.app.prod.example). `DATABASE_URL`, `REDIS_URL` and the
   Application Insights string are Container Apps secrets, never plain values;
   `AZURE_CLIENT_ID` names the identity for `DefaultAzureCredential`.
4. **Frontend.** `dataq-app-frontend` proxies `/api/*`, `/mcp` and `/healthz` to the api
   (`DATAQ_API_UPSTREAM`), so `CORS_ALLOW_ORIGINS` stays empty. The api's internal ingress
   takes plain HTTP (`allow_insecure_connections = true`, Container Apps' internal pattern),
   and nginx must proxy as HTTP/1.1 or the ingress answers `426`; the shipped config does.
5. **ADF failure alerts** — an Azure Monitor alert rule whose action group posts to the public
   **frontend** origin, `<frontend>/api/v1/orchestration/events/adf` (proxied to the api).
   Configure it after the first deploy.

   **Get the URL from the app:** as a workspace admin, **Admin → Integrations** shows the
   ready-to-paste ADF URL (public host plus the current `?token=` from Key Vault) and the
   Airflow and dbt URLs. `PUBLIC_BASE_URL` supplies the host. Paste the ADF URL into the action
   group's webhook and turn **"Enable the common alert schema" on**: the receiver keys on
   `schemaId=azureMonitorCommonAlertSchema`, acknowledges `reconciling` and polls at once, so
   the failed run lands in `pipeline_runs` within seconds. A legacy-schema body gets a `422`.

   Or build it from the CLI:

   ```bash
   FE_HOST=$(az containerapp show -n dataq-app-frontend -g <resource-group> \
     --query properties.configuration.ingress.fqdn -o tsv)
   # ADF_WEBHOOK_SECRET_NAME (default 'adf-webhook-secret') is the Key Vault secret name.
   TOKEN=$(az keyvault secret show --vault-name <key-vault-name> --name adf-webhook-secret \
     --query value -o tsv)
   printf 'ADF webhook URL: https://%s/api/v1/orchestration/events/adf?token=%s\n' \
     "$FE_HOST" "$TOKEN"
   ```

   ⚠️ The printed URL **contains the shared secret** (ADR 0006). Paste it straight into the
   action group; never commit it or run this where output is logged. Re-run after a rotation.

   The token goes into the URL un-encoded and the receiver compares the URL-decoded value, so
   the secret must be **URL-safe** (`openssl rand -hex 32`; the stack generates one). Percent-encode
   a secret containing `+` `/` `=` `&` `#` or a space, or auth fails with `401`.

   The Airflow callback URL carries **no secret**: the payload is HMAC-signed in a header
   (ADR 0007), with the key in the DAG snippet ([integrations/airflow/](../integrations/airflow/)).

## GitHub config the workflows read

Create a `production` environment in the repository; both workflows run in it, and each
cloud's OIDC trust names its subject (`repo:<owner>/<repo>:environment:production`). The
image push uses the built-in `GITHUB_TOKEN` (`packages: write`); there is no registry secret
and no build-time frontend config.

| Workflow | Secrets | Variables |
|---|---|---|
| `deploy.yml` (Azure) | `AZURE_CLIENT_ID`, `AZURE_TENANT_ID`, `AZURE_SUBSCRIPTION_ID` (the GitHub deploy registration) | `AZURE_RESOURCE_GROUP`, `API_APP_NAME`, `WORKER_APP_NAME`, `BEAT_APP_NAME`, `FRONTEND_APP_NAME`, `MIGRATE_JOB_NAME` |
| `deploy-aws.yml` | `AWS_DEPLOY_ROLE_ARN` | `AWS_REGION`, `ECS_CLUSTER`; optional `AWS_FRONTEND_URL`, which turns on the workflow's public-surface smoke. Service names are the fixed `dataq-app-*` families. |

Both stack READMEs push these from `tofu output` with `gh` (Azure has no output for
`BEAT_APP_NAME`: it is `dataq-app-beat`). A missing variable fails the workflow's first step.

Both workflows push to and deploy `ghcr.io/<owner>/dataq-{backend,frontend}`, where `<owner>`
is the lowercased owner of the repository the workflow runs in, so a fork builds and deploys
its own images. Point the stacks at the same images with `image_owner` (default
`theurgicduke771`, the upstream images); `backend_image_repo` / `frontend_image_repo` replace
the whole path, for a registry other than GHCR. For the compose stack and the kind smoke, set
`DATAQ_IMAGE_OWNER`.

## Going live

1. Provision the resources and set the secrets and variables above.
2. Run **Deploy** or **Deploy (AWS)** (`workflow_dispatch`). Deploys are manual by policy:
   neither workflow has a push trigger.

The workflows only roll images onto resources that exist; they never run `tofu`. **A new
Container App or ECS service needs `tofu apply` first**, then the workflow — dispatching first
fails the roll against a resource that is not there.

The migration runs and must succeed **before** anything rolls. Migrations are additive, so the
running release tolerates the new schema. Always roll through the workflow: a hand-rolled
image (`az containerapp update`, a revision rollback) can reach the database ahead of its
migration.

Leave `image_tag` blank to use the commit SHA (`aws-<sha>` on AWS). Use an **immutable** tag:
Container Apps caches a tag at the node, so a rebuilt same-tag image is not re-pulled.

## Release checklist

A release is a `vX.Y.Z` tag on `main`. Beyond the pre-deploy checklist below (which applies to
the tagged SHA), every release:

- [ ] **States its rollback line** in the GitHub Release notes and the changelog's release
  heading (CONTRIBUTING rule 31a):
  `Rollback: previous images on this schema — yes | no · DB restore needed — yes | no · downgrade target <previous head>`.
  The previous head is `alembic heads` on the previous tag's tree (the upgrade-path CI step
  prints it as `<tag> head: <rev>`). "Yes / no" is what the two-step migration discipline
  guarantees; anything else is a **Breaking** entry with the reason and a migration docstring
  saying what `downgrade` loses.
- [ ] **The upgrade-path CI step is green on the last `main` run before the tag** —
  `Backend — tests` → "Upgrade path from the previous release" — so the previous tag's
  schema, seeded with that release's demo data, upgrades to this release, downgrades back
  and upgrades again. On the tagged commit itself `git describe` returns the new tag, so
  that run only proves re-runnability (the step says so); the cross-release proof is the
  run just before. Run it locally the same way against the previous tag explicitly:
  `UPGRADE_PATH_DATABASE_URL=… python -m backend.scripts.upgrade_path --tag <previous tag>`.
- [ ] **Names every one-time backfill** (`backend/scripts/…`, see the post-deploy smoke list)
  and every `MANDATORY PRE-DEPLOY` migration step in the release notes, so an operator
  upgrading across several releases finds them in one place.
- [ ] **Operators have a backup to roll back to** — the runbook
  (`docs/site/operate/backup-restore-upgrade.md`) is what the release notes point at.
- [ ] **The changelog fragments are assembled before the tag.** On a branch off `main`:
  `python scripts/changelog.py assemble --version X.Y.Z --date YYYY-MM-DD` moves every
  `changelog.d/` file into a dated section of `docs/site/reference/changelog.md` and deletes
  the fragments. Read the section as a whole, open the PR with the `no-changelog` label and
  merge it before tagging, so the tag's docs build publishes the release section.
- [ ] **The Python client version equals the tag** (`packages/dataq-client/pyproject.toml`;
  the publish workflow refuses a mismatch). The tag's workflow attaches the wheel and sdist to
  the release, creating a **draft** if none exists: publish that draft rather than a second
  release.
- [ ] **The GitHub Release body is the changelog's release section**, rollback line included.
  Every minor or major release gets a section; a patch release only when the change is
  user-visible or security-relevant.
- [ ] **The docs are published:** `/docs/<tag>/` and `/docs/latest/` both load after the tag.
  A Docs run stuck in *pending* waits behind an older run (cancel that one); a cancelled tag
  run did not publish (re-run it). If the tag's Pages deployment stalls, the tag run fails and
  dispatches a `main`-ref redeploy of the current `gh-pages` that checks `/docs/<tag>/` is
  served: confirm that Docs run went green. To run the recovery by hand:
  `gh workflow run docs.yml --ref main -f demo_only=true -f expect_version=<tag>`.

**Docs on a release tag.** The `github-pages` environment's deployment-branch policy must admit
`main` **and the tag pattern `v*`**. Without the tag policy, mike still commits `docs/vX.Y.Z/` to
`gh-pages` but the Pages deploy is rejected and the site never shows the version. Re-add it after
any environment reset:
`gh api -X POST repos/<owner>/<repo>/environments/github-pages/deployment-branch-policies -f name='v*' -f type=tag`.

## Pre-deploy checklist

Confirm the change is *ready and green* before you push it to prod:

- [ ] **Everything intended is merged to `main`** and you're deploying that known SHA (blank
  `image_tag` → the immutable commit SHA).
- [ ] **CI is fully green** on that SHA — lint, format, type-check, **all unit + integration
  tests**, the security scans (Bandit / CodeQL / secret-scan / dependency-audit), and the
  frontend E2E. The local verification battery passes too — don't let CI be the first
  feedback loop.
- [ ] **Docs are up to date** for what's shipping — the `CLAUDE.md` §13 headline and
  `docs/progress.md`; an **ADR** for any significant decision; `.env.app.example` and this
  runbook for any new config; **user docs** for any new user-facing feature.
- [ ] **DB migrations are safe** — additive and backward-compatible (nullable `ADD COLUMN`, new
  table; no `DROP`, rename or `NOT NULL` without a default in the same release as the code that
  needs it), with `upgrade` **and** `downgrade` run locally. An `ALTER` on a hot table (`runs`,
  `results`, `pipeline_runs`, `connections`, `checks`) can queue behind a live worker's lock:
  deploy it off-peak, and know the [recovery](#recovering-a-migration-that-hangs).
- [ ] **Migration-specific pre-deploy steps have been run.** A revision that needs a manual step
  against the live database *before* the migrate job carries a **`MANDATORY PRE-DEPLOY`**
  section in its own docstring in `backend/alembic/versions/` (kept there, not here, so it
  cannot drift). List the revisions pending on prod (`alembic current` vs `alembic heads`), read
  each one's docstring, run what it says and confirm the result. Today one revision has one:
  **`7d25617cfaf0`** (v1.1.0: nullable `aad_object_id`, unique `lower(email)`) needs a
  duplicate-email audit first, or the index creation fails and the migrate job aborts.
- [ ] **Release steps before the new beat starts have been run.** A release's **Breaking**
  changelog entries name any step that must run before its beat schedules anything. Each is
  read-only and safe to re-run:

  | Script | Since | What it does |
  |---|---|---|
  | `python -m backend.scripts.audit_cron_croniter7` (from the new image) | v1.4.0 | lists every stored schedule whose meaning changes under the new cron library, so each can be rewritten with `*` or `*/N` first |
- [ ] **Distribution compliance is automatic — confirm it ran.** Both images carry
  `/THIRD-PARTY-NOTICES.md` (the frontend also serves it at `/third-party-notices`), and on a
  release tag `publish-images.yml` attaches the notices plus a Syft SPDX SBOM per image to the
  GitHub Release. The licence gate (`scripts/check-licenses.py`, CONTRIBUTING rule 40) runs in
  CI and in the backend image build; see `docs/site/security/compliance/third-party-notices.md`.
- [ ] **Config and secrets are in place** — the GitHub secrets and variables and the secret-store
  entries (see the [prerequisites](#before-you-deploy-production-prerequisites)), especially any
  key this release adds.

### Post-deploy smoke checklist

After the workflow is green, confirm the app is **healthy and fully functional** — not just
answering `200`. Work top-down:

- [ ] **It's up and reachable** — `GET /healthz` → `200`; the SPA root and a deep link load.
- [ ] **A user can sign in** — complete the deployment's sign-in flow (OIDC or email code)
  end-to-end and land on the dashboard as a real user.
- [ ] **The UI renders** — walk the key pages (Dashboard, Connections, Suites, Results, Profile,
  Admin) with data and **no console or network errors**, on **desktop and mobile** viewports.
- [ ] **Every high-level capability works end-to-end** — add or edit a connection and **test**
  it; author a check; **trigger a run** and follow progress → results → redacted failing
  samples; dashboard trends; a schedule; an alert delivered; the **MCP tools** answering an AI
  client. Exercise harder whatever the release touched.
- [ ] **Auth and guards hold** — unauthenticated API and MCP requests get `401`, and no API
  schema is public: `/docs`, `/redoc` and `/openapi.json` on the public origin return the
  **SPA's `index.html`** (nginx serves the shell for every path it does not proxy), not Swagger
  UI or JSON. The api's own `ENVIRONMENT=prod` gate also hides them on its internal ingress.
- [ ] **Every service rolled** — api, worker, **beat** and frontend each run the **deployed tag**
  (check each one; a service that never starts is invisible to a smoke of the public surface),
  the migration `Succeeded`, beat logs `beat: Starting`, orchestration polling reads the secret
  store, and telemetry shows no new errors.
- [ ] **One-time backfills for this release have been run.** Some data fixes are idempotent
  scripts under `backend/scripts/`, run once against the live database after the code lands;
  the release notes name them. Each is safe to re-run:

  | Script | Since | What it does |
  |---|---|---|
  | `python -m backend.scripts.redact_stale_incident_evidence` | v1.2.0 | masks incident evidence stored before evidence was redacted at build time |
  | `python -m backend.scripts.clear_misprobed_dmf_capability` (dry run; `--apply` writes) | v1.2.0 | clears a false "DMF unavailable" on Snowflake connections so they read "not yet tested"; never contacts Snowflake |
  | `python -m backend.scripts.backfill_suite_assets` | v1.3.0 | links suites created by a data-contract import to their table's asset |
- [ ] **Email OTP, if `AUTH_EMAIL_*` is set** — as a workspace admin, `POST
  /api/v1/admin/auth-email/test` and confirm the message lands. A non-2xx names the failing
  stage in `error.detail.stage` (`connect` / `tls` / `auth` / `send`):
  ```bash
  # $FE from the probes below; $TOKEN an admin's bearer (a PAT, or on Azure
  # `az account get-access-token --resource api://<api-client-id>` — see Operational notes).
  curl -s -X POST -H "Authorization: Bearer $TOKEN" $FE/api/v1/admin/auth-email/test | jq
  ```
- [ ] **(Optional, deeper)** the live-smoke lanes: `frontend/e2e-live/` (gated on
  `E2E_LIVE_BASE_URL`), `backend/scripts/e2e_smoke.py` in `DATAQ_BEARER` mode, and the MCP
  four-question smoke ([Deployment → Verify](../docs/site/operate/deployment.md#verify)).

**Quick reachability and auth probes** (no token — a `401` *is* the pass for an auth-gated
route; everything goes through the public **frontend** host, since the api has no public
ingress):

```bash
FE=https://<your-frontend-host>   # Azure: az containerapp show -n dataq-app-frontend -g <rg> \
                                  #   --query properties.configuration.ingress.fqdn -o tsv
curl -s -o /dev/null -w "healthz   %{http_code}\n" $FE/healthz       # 200
curl -s -o /dev/null -w "api       %{http_code}\n" $FE/api/v1/me     # 401
curl -s -o /dev/null -w "mcp GET   %{http_code}\n" $FE/mcp/          # 401, NOT 421
curl -s -o /dev/null -w "mcp POST  %{http_code}\n" -X POST -H "content-type: application/json" $FE/mcp/  # 401, NOT 421
curl -s $FE/openapi.json | head -c 200; echo   # the SPA's HTML shell, not a JSON schema

# Azure: api, worker and beat on the deployed tag?
for app in api worker beat; do
  az containerapp revision list -n dataq-app-$app -g <rg> \
    --query "[?properties.active].properties.template.containers[0].image" -o tsv
done
```

A `421 Misdirected Request` on `/mcp/` is FastMCP's DNS-rebinding guard rejecting the proxied
`Host`: add it to `MCP_ALLOWED_HOSTS`.

## Recovering a migration that hangs

**Symptom.** The migrate job stays `Running` while authenticated requests start *hanging*
(timeouts, not errors). `/healthz` stays green, because it only proves the process is alive.

**Cause.** A migration that needs `ACCESS EXCLUSIVE` (any `ALTER TABLE`) queues behind a lock
held by the running apps, and in Postgres a *queued* exclusive lock blocks **every new
reader** of that table. Stopping the job does not stop its Postgres backend: it stays queued
and blocking, and a retry queues behind it.

**Remediation, in order:**

```bash
# 1. Confirm it: what is waiting, and what holds the lock it wants.
psql "$DATABASE_URL" -c "
  SELECT pid, state, wait_event_type, left(query, 60) AS query, age(clock_timestamp(), query_start) AS age
  FROM pg_stat_activity WHERE state <> 'idle' ORDER BY query_start;"

# 2. Stop the migration (this does NOT clear its backend).
az containerapp job execution list -n dataq-app-migrate -g <rg> -o table
az containerapp job stop -n dataq-app-migrate -g <rg> --job-execution-name <name>
#    AWS: aws ecs stop-task --cluster <cluster> --task <migrate-task-arn>

# 3. Clear the stuck backend…
psql "$DATABASE_URL" -c "SELECT pg_terminate_backend(<pid>);"
# …or, if that is not enough, restart the server.
az postgres flexible-server restart -n <server> -g <rg>
#    AWS: aws rds reboot-db-instance --db-instance-identifier <instance>

# 4. Re-run the deploy.
```

**What makes it fail fast instead:**

- `lock_timeout = 15s` on the migration engine (`backend/alembic/env.py`): a contended
  migration aborts loudly instead of queueing and stalling readers. A failed deploy is better
  than a hang, but still a failed deploy, so hot-table migrations still want an off-peak window.
- `GET /readyz` runs a real database read under a 2 s `statement_timeout`, so read
  degradation is visible. `/healthz` is liveness only, on purpose: a liveness probe that fails
  on a database problem gets containers killed, which turns degradation into an outage.
  `/readyz` also reports the broker as `reachable`, `unreachable` or `unknown` without letting
  it change the status: most of the API works without Redis, and a shared broker's blip would
  otherwise pull every replica at once. Each API instance checks the broker every 10 s on its
  own and logs `broker_unreachable` on a change, so alert on that event on every stack.
- `transaction_per_migration`, so one revision can step out with
  `op.get_context().autocommit_block()` and run `CREATE INDEX CONCURRENTLY` instead of taking
  a write-blocking lock on a hot table.

## AWS deployment

The AWS stack is a peer of the Azure one, behind the same app seams (ADR 0010/0013/0028).

- **Infra runbook:** [`terraform/aws/README.md`](terraform/aws/README.md) — the stack (ECS
  Fargate api/worker/beat/frontend + migrate task, RDS, ElastiCache, Cognito, Secrets Manager,
  CloudFront → ALB, WAF, SES, ADOT sidecars → X-Ray), the apply recipe, state encryption, and
  the `-replace` procedure for task-definition changes.
- **Deploy workflow:** [`deploy-aws.yml`](../.github/workflows/deploy-aws.yml) — build to GHCR
  (`aws-<sha>`) → migrate `run-task` gated on exit 0 → ECS rolls verified against the primary
  deployment's image → the optional public-surface smoke.

The AWS values for the prerequisites table, all set by the stack:

| Setting | AWS value |
|---|---|
| `SECRET_STORE` | `aws_secrets_manager` + `AWS_SECRETS_MANAGER_PREFIX` (default `dataq/`), through the **ECS task role**; no stored credential. Datasource credentials land as `<prefix>/conn-<type>-<qualifier>-<env>-<shortid>`, the same naming as Key Vault. |
| OIDC (backend) | `OIDC_ISSUER` = the Cognito pool issuer, `OIDC_AUDIENCE` = the SPA client id (`OidcBearerScheme`, ADR 0026 amendment). Cognito access tokens carry no `email`; it comes from the userinfo endpoint. |
| OIDC access gate | `OIDC_ALLOWED_EMAILS` / `OIDC_ALLOWED_DOMAINS` from the stack's variables. The primary gate is the IdP: the pool sets `allow_admin_create_user_only`. |
| Frontend auth | `DATAQ_AUTH_SCOPE="openid email profile"` and `DATAQ_AUTH_LOGOUT_STYLE=cognito`. |
| `REDIS_URL` | `rediss://…?ssl_cert_reqs=required` (ElastiCache TLS). |
| `RATE_LIMIT_XFF_TRUSTED_HOPS` | `3` (CloudFront → ALB → nginx). |
| Email alerts | SES, from the `alert_email` (sender) and `alert_email_to` (recipients) variables. A sandboxed SES account needs each identity verified once. |
| Observability | `OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318` → ADOT sidecar → X-Ray traces and CloudWatch logs; container logs in CloudWatch `/dataq-app/*`. |

## Operational notes

- **A worker `command` (queue list, flags) change needs a coordinated Terraform apply, not just
  an image roll (#1777).** The Deploy workflow only rolls the container image — it never
  re-applies `containerapps.tf`/`ecs.tf` — so a change to the worker's `-Q` queue list (or any
  other command-array edit) sits inert in the IaC file until someone runs `tofu apply`
  separately. On **AWS** this needs the explicit `tofu apply -replace=aws_ecs_task_definition.worker`
  + `update-service` dance above (`container_definitions` is under `ignore_changes`); on **Azure**
  a plain `tofu apply` picks it up. Shipping the routing-side change (e.g. a new `task_routes`
  entry) without applying the matching command change in the same coordinated step means the
  worker silently never consumes the new queue — messages queue forever with no error.
  Worker *pool* size is deliberately NOT a command flag for this reason: `worker_concurrency`
  is set in `celery_app.py` from `WORKER_CONCURRENCY` and ships with the
  image roll; before that the prefork default read the host's core count and the two clouds ran
  4 and 2 on identical 1-vCPU tasks.
- **The worker pool is 2, and it ships with the image — no IaC step.** It was 4 until the
  concurrent-peak measurement (see "Worker concurrency and run admission" in
  [perf-baseline.md](../docs/site/architecture/perf-baseline.md)) put four overlapping 1M-row
  flat-file runs at ~3.1 GiB of child resident memory against a 2 GiB container. A plain image
  roll applies it; no `tofu apply`. **After the rollout, watch:** the `celery` queue depth on the
  admin health page (two slots drain a schedule collision more slowly — a standing backlog means
  the worker wants more replicas, not more slots), worker OOM restarts (should stop), and
  `llm_invoke` latency — the worker consumes `-Q celery,llm` round-robin, so a queued LLM call is
  *fetched* fairly but still needs one of the two slots, and two long suites can hold both.
  Persistent LLM-call latency behind long suites is a case for a second worker replica or a
  dedicated `llm` worker, not for raising the pool back.
- **The OpenTofu state passphrase is a data-at-rest key, not a credential (#1087).** State is
  encrypted (AES-GCM / PBKDF2), and the passphrase lives in each stack's gitignored
  `terraform.tfvars`. It **cannot be revoked and cannot be re-minted**: losing it makes
  `terraform.tfstate` unrecoverable. **Keep a second copy off the machine.** What it does and
  does not protect against is in [terraform/azure/README.md](terraform/azure/README.md).
- **Env set out-of-band must go back into the stack.** The Deploy workflows never run `tofu`,
  so an env var set with `az containerapp update --set-env-vars` exists only on the live app,
  and **the next `tofu apply`, for any reason, deletes it.** Treat such a change as temporary
  and land it in `containerapps.tf` in the same session. Before an apply, diff the env **name
  sets** from `tofu show -json`: the azurerm provider renders `env` positionally, so the
  readable plan looks like a reshuffle and hides what changes. A periodic `tofu plan` showing
  `No changes` is the check that the stack still describes production. (On AWS an env change
  goes through the `-replace` procedure above.)
- **Restart dependent services after an infrastructure secret changes** — a recreated Postgres
  server, a rotated database or Redis password. Both clouds inject these at start, so running
  revisions keep the old value until restarted. Datasource credentials are read at run time and
  need no restart.
- **Shared resources.** With `create_shared_resources = false` the resource group, Container
  Apps environment and Postgres server are read as data sources and never destroyed by the
  stack. With the default, the stack owns them, and `tofu destroy` removes them.
- `key_vault_purge_protection` is off by default, so a destroy and re-apply can reuse the vault
  name; set it **true** for a hardened production vault (irreversible). Every secret in the vault
  (webhook secrets, connection credentials) can be re-entered or rotated, so with it off an
  accidental delete costs a re-mint, not data.
- **The Azure CLI is pre-authorized on the API scope**
  (`azuread_application_pre_authorized.azure_cli_on_api` in `terraform/azure/sso.tf`), so an
  operator can mint a bearer non-interactively with
  `az account get-access-token --resource api://<api-client-id>` for the live smoke,
  `e2e_smoke.py` or a quick API call. The signed-in user still needs a DataQ account, and
  suite-level authorization applies as usual. Personal access tokens (`dq_live_…`, ADR 0026)
  are the standing credential for API and MCP clients on every deployment.
- **Workspace admins see every suite** ([ADR 0027](../docs/site/adr/0027-suite-permission-model-workspace-admin.md),
  [ADR 0033](../docs/site/adr/0033-workspace-roles-rbac.md)): an admin reads **all** suites' results,
  including failing-row samples (`results.sample_failures`, where PII lands), and can manage or
  delete any suite. **Keep admins few.** For a PHI or otherwise regulated deployment, put the
  data-access audit trail (`GET /api/v1/admin/audit-events`, see
  [Security & data handling](../docs/site/security/overview.md#authentication--access)) in place
  before granting admin broadly.

## Upgrading the Redis server

The Redis **server** is pinned to 7.x in four places: both compose files, the Azure Container App
(`deploy/terraform/azure/redis.tf`) and AWS ElastiCache (`deploy/terraform/aws/elasticache.tf`).
`backend/tests/test_redis_server_pin.py` fails if any of them moves, because Dependabot doesn't
watch Docker images or IaC engine versions. Redis 8 bundles the **Vector Sets** module, which
carries an unpatched remote-code-execution class (duplicate HNSW node IDs through `RESTORE`,
then `VREM` / `VLINKS`). Before moving to 8.x:

1. Run `MODULE LIST` on the new server and confirm the vector-sets module is not loaded. Don't
   assume the default.
2. If it is loaded, disable module loading, or confirm the duplicate-HNSW-ID path is fixed
   upstream by then.
3. Keep `--requirepass` and internal-only ingress (`external_enabled = false` on Azure, the
   security group on AWS) regardless.
4. Don't read "the image built and Celery connected" as proof: a working broker shows
   reachability, not that the command surface is absent.
5. Update the pin test in the same PR.

This is the **server**. The unrelated `redis-py` client pin (8.x ignored in `dependabot.yml`,
because `kombu[redis]` caps `redis<6.5`) is a different thing. The Helm chart brings no Redis:
it uses the one you point it at, so apply the same checks to that server.
