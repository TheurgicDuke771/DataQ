# DataQ — deployment guide

How DataQ v1 is deployed to **Azure and AWS — two parallel, independently live
deployments**, not a primary and a fallback. Infrastructure for both is **in-repo
OpenTofu** (`deploy/terraform/azure/` and `deploy/terraform/aws/`, both applied —
[ADR 0024](../docs/site/adr/0024-app-deployment-infrastructure.md)); each app rolls out via
its own workflow (Azure: [.github/workflows/deploy.yml](../.github/workflows/deploy.yml);
AWS: [.github/workflows/deploy-aws.yml](../.github/workflows/deploy-aws.yml), both
`workflow_dispatch`). Both stacks are **live** — this is the runbook to provision a
fresh environment and to deploy a new image, on either cloud. Related: [ADR 0025](../docs/site/adr/0025-production-image-pip-slim.md)
(slim+pip image), [ADR 0023](../docs/site/adr/0023-container-image-registry-ghcr.md) (GHCR).

This guide is written Azure-first because Azure was built first and most of the prose
below (Key Vault, Azure AD, Container Apps) describes it in detail; the [AWS
deployment](#aws-deployment) section covers the AWS-specific equivalents. Neither cloud
is a fallback for the other — no Azure resource names are hardcoded in app code, cloud
identity lives only behind the app's seams (ADR 0010/0013), and each cloud's manifests
are infra config, not business logic.

For a customer's own Kubernetes cluster, the portable artifact is the Helm chart in
[`deploy/helm/dataq/`](helm/dataq/) — install, upgrade and rollback are in
[Install on Kubernetes (Helm)](../docs/site/operate/kubernetes.md).

## Before you deploy: production prerequisites

Read this before a production rollout. It's the "what must change, what access you
need, and what your cloud must provide" checklist; the [provisioning runbook](#one-time-provisioning)
below is the how.

### 1. What you must change (never ship the eval/dev defaults)

The prebuilt-image quickstart ([docs/getting-started](../docs/site/get-started/install.md)) boots
into **email-OTP sign-in by default** (#1150) — a bundled Mailpit catcher stands in for
an SMTP relay, uses a passwordless DB, and binds to loopback. Leaving
`DATAQ_SIGNIN_EMAIL` unset entirely refuses to start rather than silently picking a
mode for you. A production deployment must flip all of the following. Values live in
[`deploy/.env.app.prod.example`](.env.app.prod.example) (app settings) +
[`deploy/terraform/azure/variables.tf`](terraform/azure/variables.tf) (infra):

| Setting | Eval default | Production |
|---|---|---|
| `AZURE_TENANT_ID` / `AZURE_API_CLIENT_ID` / `AZURE_SPA_CLIENT_ID` | empty | your Azure AD tenant + the two app registrations (API + SPA). |
| **Frontend auth config** | `DATAQ_AUTH_MODE=otp` (eval default — compose sets `${DATAQ_AUTH_MODE:-otp}`) | the **same generic image**, reconfigured at **runtime** — `DATAQ_AUTH_MODE=oidc` + `DATAQ_AUTH_AUTHORITY` / `DATAQ_AUTH_CLIENT_ID` / `DATAQ_AUTH_API_SCOPE` (ADR 0028). **No rebuild** — nginx injects `/config.js` from env. See [frontend/Dockerfile](../frontend/Dockerfile). Optional `DATAQ_AUTH_SCOPE` (#1347) **replaces** the requested OAuth scope string entirely for IdPs with a different scope vocabulary — AWS Cognito rejects the default list's `offline_access` (`invalid_scope`), so a Cognito deployment sets `openid email profile`; leave unset for Azure AD. Optional `DATAQ_AUTH_LOGOUT_STYLE` (#1364) selects the sign-out dialect: unset = standard OIDC RP-Initiated Logout (Azure AD); `cognito` = AWS Cognito's non-conformant `/logout`, which requires `client_id` + `logout_uri` and 400s on the standard parameters. Optional `DATAQ_ORIGIN_SECRET` (#1355) arms the origin-secret guard: nginx 403s any request not carrying the matching `X-DataQ-Origin-Secret` header (a fronting CDN stamps it on origin fetches — on AWS, CloudFront's custom origin header; any CDN that can set a static origin header works). **Alphanumeric values only** (the nginx map uses `:` as its delimiter); empty = guard fully open, the compose/BYOL/Azure default. The load-balancer health check must probe the guard-exempt `/_alb-health`. |
| `SECRET_STORE` | `openbao` (local/eval — ADR 0039) | **`azure_key_vault`** + `AZURE_KEY_VAULT_URL` + the managed identity's `AZURE_CLIENT_ID` (#408). On AWS: **`aws_secrets_manager`** + `AWS_SECRETS_MANAGER_PREFIX` (#1337/#1338) — the app reads/writes Secrets Manager under `<prefix>/…` via the ECS task role (boto3's ambient credential chain; no stored bootstrap credential). See [AWS deployment](#aws-deployment). |
| `DATABASE_URL` / `REDIS_URL` | inline, passwordless | Key Vault-backed Container Apps secrets — **never literals**; real credentials. A TLS redis uses the `rediss://` scheme; celery requires an explicit `ssl_cert_reqs` query parameter on it and the app defaults `ssl_cert_reqs=required` when absent (#1363 — without the default, a bare `rediss://` URL crash-loops the worker at boot with `ValueError: A rediss:// URL must have parameter ssl_cert_reqs`, the #1361 failure). An explicit value, even a weaker one, is never rewritten. |
| `CORS_ALLOW_ORIGINS` | n/a (same-origin) | empty — the frontend Container App proxies `/api` same-origin (ADR 0028); set the SPA origin only if you split them. |
| `PUBLIC_BASE_URL` | n/a | the public origin — used to assemble inbound webhook URLs **and** the "View run" deep links in Slack/email alerts (#416); unset → alerts omit the link. |
| `WORKSPACE_ADMIN_EMAILS` | seeded dev user | a **minimal** real allowlist — admins can read every suite's failing-row samples (see [Operational notes](#operational-notes)). |
| `RATE_LIMIT_ENABLED` | `true` | keep **`true`** — the fixed-window throttle on every public surface (REST + webhooks + `/mcp`), ADR 0035. Fail-open (a Redis outage disables it, logged); set `false` only to fully disable. |
| `RATE_LIMIT_AUTHENTICATED_PER_MINUTE` / `RATE_LIMIT_UNAUTHENTICATED_PER_MINUTE` / `RATE_LIMIT_WEBHOOK_PER_MINUTE` | `300` / `120` / `120` | per-minute caps, keyed per `sha256(bearer)` (authenticated) or client-IP (rest). The webhook cap is **per provider + IP** (#785) — each of adf/airflow/dbt has its own bucket at this cap; the per-IP webhook *total* is `RATE_LIMIT_WEBHOOK_IP_PER_MINUTE`. Defaults are generous; **tighten `RATE_LIMIT_WEBHOOK_PER_MINUTE`** to your orchestrator's real callback cadence. |
| `RATE_LIMIT_WEBHOOK_IP_PER_MINUTE` | `240` | per-IP ceiling across **all** webhook buckets from one IP (#785) — bounds the aggregate a single IP can spend by rotating provider segments; without it, per-provider buckets would multiply the per-IP webhook budget. |
| `RATE_LIMIT_AUTH_PER_MINUTE` | `10` | strict per-IP cap for `/api/v1/auth/*` (OTP mint/verify, #1127) — checked **before** the bearer branch, so a token can't dodge it. This is the per-IP **backstop**; the tight screw is `AUTH_OTP_REQUEST_PER_EMAIL_PER_10MIN` below. **Tuning note (NAT pools):** per-IP buckets fold onto `RATE_LIMIT_IPV4_PREFIX` (default /24), so an entire corporate-NAT or campus egress range shares these 10 requests/minute — a burst of simultaneous sign-ins from one office can lock the pool out for the window. If your users sign in from behind one egress, **raise this** (30–60 is still a meaningful cap) rather than narrowing the global prefix to /32, which would strip NAT-evasion protection from the `webhook` and `unauth` classes too. The per-email counter is what actually bounds abuse per mailbox, and it is unaffected by NAT. |
| `RATE_LIMIT_LLM_PER_MINUTE` | `10` | per-principal cap on LLM feature **mutations** (POST/PUT/PATCH/DELETE under `/api/v1/llm/`, plus the admin live-probe `POST /api/v1/admin/llm/test`, ADR 0042) — each request is an outbound model call the workspace pays for. Keyed per `sha256(bearer)`; GET polling of `/api/v1/llm/invocations/*` stays in the ordinary authenticated class so a UI polling a pending generation never spends this budget. |
| `RATE_LIMIT_LLM_IP_PER_MINUTE` | `30` | per-IP ceiling across **all** llm buckets from one IP — the rotated-token backstop for the llm class (a client cycling fresh bearers mints fresh per-token buckets but shares this ceiling). |
| `RATE_LIMIT_IP_PER_MINUTE` | `1200` | per-IP ceiling across **all** bearer buckets from one IP — the rotated-token backstop (a client cycling a fresh random `Bearer` per request can't mint unlimited fresh per-token buckets to dodge the cap). Applies only to the `default` (bearer) class; the unauth class is already per-IP, the webhook class has its own ceiling above. |
| `RATE_LIMIT_IPV4_PREFIX` / `RATE_LIMIT_IPV6_PREFIX` | `24` / `64` | per-IP buckets key on this address **prefix**, not the full address (#789) — a rotating NAT/proxy pool inside one allocation shares a bucket instead of diluting the cap across sibling /32s. `/32` / `/128` disable grouping; widen or narrow per deployment (a CGNAT-heavy user base may warrant `/32`). |
| `RATE_LIMIT_XFF_TRUSTED_HOPS` | `1` | number of trusted proxies that append `X-Forwarded-For` in your deployment — the real client is the entry that many hops from the right. **`1`** for a single-proxy / compose setup (rightmost); **`3`** for the ACA public-envoy→nginx→internal-envoy chain (set in the IaC stack). A chain shorter than this falls back to the socket peer. |
| `AUTH_EMAIL_SMTP_HOST` / `_PORT` / `_USERNAME` / `_FROM` / `_PASSWORD_SECRET_NAME` | unset | email OTP sign-in (ADR 0032) — the third authenticator, for deployments with **no IdP**. Set all four (port defaults to 587) to enable the mailer; the password resolves from the SecretStore **by name**. Deliberately separate from the `EMAIL_*` alert mailer, so a misconfigured alert channel can never block sign-in. **A partial block refuses to boot**, naming the missing vars. **Verify it actually works** with the admin SMTP pre-flight test (#737) — `POST /api/v1/admin/auth-email/test` as a workspace admin sends a real message to the caller's own address and, on failure, names the exact transport stage that broke (`connect` / `tls` / `auth` / `send`) in the error envelope's `detail.stage` — catches a misconfigured relay at install time instead of at a teammate's first sign-in attempt. **`/mcp` stays mounted in this mode** (#1128) — but with no IdP there is no bearer token to validate, so a **PAT (`dq_live_…`) is the only credential it accepts**: raw JWTs and session cookies are both rejected. Tell MCP users to mint an API key. |
| `AUTH_EMAIL_TLS_MODE` | `starttls` | the OTP mailer's SMTP transport ([#1146](https://github.com/TheurgicDuke771/DataQ/issues/1146)) — `starttls` (default, unchanged: connect in the clear on 587, then upgrade) / **`implicit`** for a submission relay on **:465** (SMTPS — the socket is TLS from the first byte, so `starttls` would fail against it) / **`none`**, a deliberate PLAINTEXT downgrade for a loopback/same-host relay or a throwaway test rig ONLY — the code and the SMTP password cross the wire unencrypted, and every send logs a loud `otp_smtp_tls_disabled` warning naming it. There is deliberately **no** verify-off/insecure-skip option alongside this: `AUTH_EMAIL_CA_BUNDLE` below covers the legitimate "my relay's cert isn't publicly trusted" case, and weakening certificate verification was rejected as a shortcut around it. |
| `AUTH_EMAIL_CA_BUNDLE` | unset | a PEM path of CA certificate(s) the OTP mailer's SMTP connection trusts **instead of** the system store — for an internal relay signed by a private CA ([#1146](https://github.com/TheurgicDuke771/DataQ/issues/1146)). Scoped to the mailer's own per-send `SSLContext` only — it never touches the process-wide trust store, which is exactly the footgun this replaces: before this option, the only way to reach a private-CA relay was `SSL_CERT_FILE` on the whole api/worker process, silently reconfiguring every OTHER TLS client too (Key Vault, Snowflake, ADLS, webhooks). A path that doesn't name an existing file **refuses to boot**, naming it — the same fail-at-startup discipline as the mailer block above, not a `FileNotFoundError` on the next sign-in attempt. |
| `ADMIN_EMAIL_PREFLIGHT_PER_10MIN` | `3` | per-**admin** cap on `POST /api/v1/admin/auth-email/test`, 10-minute window ([#1147](https://github.com/TheurgicDuke771/DataQ/issues/1147)). Every call opens a **real SMTP connection to your relay**, and the endpoint otherwise sits in the generic `RATE_LIMIT_AUTHENTICATED_PER_MINUTE` class (300/min per token) that was sized for ordinary API traffic — a scripted or compromised admin token could burn hundreds of connections a minute and get your **sending account throttled or blocked by the relay**, which takes the real sign-in mailer down with it. Over the cap is a plain `429` (`preflight_rate_limited`, `detail.retry_after_seconds`) — there is no anti-enumeration reason to soften it, the caller is a known admin. Uses the **same counter store** as `AUTH_OTP_REQUEST_PER_EMAIL_PER_10MIN` but a **separate key space**, so the two budgets never consume each other; keyed on a digest of the admin's user id, never their address. Counts **before** the send, so a failed attempt still spends a slot. Fails **open** if the counter store is down. **`0` disables the cap** — the endpoint falls back to the 300/min class, re-accepting the #1147 risk in full. |
| `AUTH_OTP_ALLOWED_EMAILS` / `AUTH_OTP_ALLOWED_DOMAINS` | unset | **mandatory** signup allowlist — there is no open registration (DataQ holds failing-row samples, which are PII). At least one entry is required whenever the mailer block is set, or the app refuses to boot. Bootstrap: put your own address in this list **and** `WORKSPACE_ADMIN_EMAILS`. |
| `AUTH_SESSION_TTL_HOURS` | `24` | session cookie lifetime — a fixed horizon with **no refresh token**; re-running the OTP flow is the refresh. Expiry and logout revocation are enforced on every request. |
| `AUTH_SESSION_COOKIE_SECURE` | unset (inferred) | when unset, `Secure` is inferred from `X-Forwarded-Proto` — only trustworthy if the proxy forwards the **real** client-facing scheme. The reference frontend nginx now does: it forwards the **edge's** header and falls back to its own `$scheme` only when there is none (direct connection) — [#1138](https://github.com/TheurgicDuke771/DataQ/issues/1138); before that fix it overwrote the header with its own plaintext upstream scheme and the cookie shipped **without** `Secure` over HTTPS. Behind your **own** proxy, verify the forwarding — or set this to `true` explicitly, which is valid belt-and-braces on any HTTPS deployment and stops consulting the header at all. Leave unset only for genuinely plain-HTTP local dev — hard-coding `true` there breaks the cookie *silently* (the browser accepts the `Set-Cookie` and then never sends it back). **Runbook note:** the fix rides the **frontend image**, so an existing deployment picks it up on the next frontend roll; until then, or to be certain, set `AUTH_SESSION_COOKIE_SECURE=true` on the api Container App. |
| `AUTH_OTP_REQUEST_PER_EMAIL_PER_10MIN` | `3` | per-**mailbox** cap on code requests, 10-minute window (#1127). **Active regardless of `RATE_LIMIT_ENABLED`** — dev and E2E disable the middleware, and a mail-bomb control a test harness switches off is not a control. Fails **open** if Redis is down (logged once, never the address). A throttled request returns the same uniform `ok` as a successful one; a 429 would tell an attacker which addresses are allow-listed. |
| `AUTH_OTP_REQUEST_MIN_SECONDS` | `1.0` | constant-time **floor** on `POST /api/v1/auth/otp/request` ([#1137](https://github.com/TheurgicDuke771/DataQ/issues/1137)) — every uniform response (sent / ineligible / throttled) is held to this minimum, so the code-mint + SMTP round trip an eligible address pays no longer stands out against an ineligible one's in-memory lookup. Error responses (502/503) are deliberately **not** padded — they are already non-uniform by design (a mail outage is operator-visible, not a per-address secret). Raise it if your relay is routinely slower than a second; **`0` disables the floor — re-opens the #1137 timing channel**. Not a constant-time guarantee: a send slower than the floor still overruns it, bounded by `AUTH_EMAIL_TIMEOUT_SECONDS`. |
| `AUTH_OTP_VERIFY_MIN_SECONDS` | `0.5` | the same **floor** on `POST /api/v1/auth/otp/verify` ([#1141](https://github.com/TheurgicDuke771/DataQ/issues/1141)). Every rejected code answers a byte-identical 401, but an address with a **live code outstanding** pays an `UPDATE … RETURNING` + commit that an address with none never pays — and that difference is cheap to set up, because a code is minted **only for an allow-listed address**, so one `otp/request` against the address being probed (uniform `ok` either way, revealing nothing itself) creates it for the price of a per-email quota slot. Every 401 is held to this minimum. A **successful** verification is deliberately **not** padded (a 200 already separates itself, to a caller who by definition knows the code), so real sign-ins stay snappy; neither is the 503 for an unconfigured deployment. Half the request-side floor because there is no SMTP tail to clear — only two DB round trips. **`0` disables it — re-opens the #1141 timing channel.** Same caveat: a DB round trip slower than the floor overruns it. |
| **Frontend OTP mode** | `DATAQ_AUTH_MODE=otp` (already the eval default, #1150) | set `DATAQ_AUTH_MODE=otp` **together with** the backend block above — these are **two coordinated selectors** (ADR 0032 decision 2) and neither can infer the other. Backend OTP on + frontend on `oidc` ⇒ the SPA shows an OIDC flow against an IdP that is not configured; frontend `otp` + backend off ⇒ the code form 503s. |
| `COMPARISON_MAX_ROWS` | `100000` | default per-side row cap for `comparison` checks (ADR 0015) — both sides materialize in worker memory for the diff, so this is a memory guardrail; over-cap runs **fail fast** (never a silently truncated diff). A check's `config.max_rows` overrides it. |
| `RUN_MAX_SCAN_BYTES` | `134217728` (128 MiB) | scale-aware execution ([#595](https://github.com/TheurgicDuke771/DataQ/issues/595)) — hard cap on the size of a **flat file** a run may materialize. Checked by a one-call size probe *before* the download, so an over-cap target ends the run `failed` with a message naming the file, both numbers and this knob — instead of the kernel SIGKILLing the Celery child and the run sitting `running` until the stuck-run reaper ([#755](https://github.com/TheurgicDuke771/DataQ/issues/755)). Measured expansion is ~8–9× object bytes → worker RSS, so 128 MiB lands a full read near 1.2–1.3 GiB on the 2 GiB worker (`docs/site/architecture/perf-baseline.md`, "The caps, and why they are where they are"). **Raise it only with the worker's memory limit in hand**; `0` disables the cap *and* the probe. Bypassed — deliberately — when the suite's run target declares `sampling`, because a sampled read is bounded by the sample. **A second, narrower meaning as of #2000:** it also caps the CSV bounded-head-read's growing window (the column profiler, and a sampled run's own CSV head read) — a target sample that can't be reached within this many bytes raises a classified error rather than growing the window past the cap toward the object's own size. `0` disables that check too. **Since #2011 it bounds the fetch, not only the decision to grow:** no window is requested larger than the cap, so a cap that is not a whole number of doublings of 1 MiB (128 MiB is; `100000000` is not) no longer lets a read overshoot it and finish at EOF — set it to a power-of-two multiple of 1 MiB to keep every byte of the budget usable. Deliberately reuses this setting rather than adding a second one; raising it for a wide-row CSV widens both meanings at once. |
| `RUN_MAX_SCAN_ROWS` | `1500000` | the same guardrail for **Unity Catalog's DataFrame lane** (`UC_SQL_PUSHDOWN=false`, sampled suites, `to_be_of_type`), where a `COUNT(*)` is exact and free so the cap is in rows. The SQL-pushdown lane never materialises rows, so the cap does not apply there. Sits between the 1M rung that passed and the 2M rung that OOM-killed the child. Also bounds a declared **sample** — a sample bigger than this is refused on its own terms. `0` disables the cap and the count probe. Neither cap applies to Snowflake, which pushes every expectation down as SQL and never materializes rows. |
| `RUN_MAX_FRAME_BYTES` | `1342177280` (1.25 GiB) | the **width-aware** guardrail for Unity Catalog's DataFrame lane. The row cap is width-blind: a 16-column table costs more than twice an 8-integer one, so a row count under the 1.5M row cap could still OOM-kill a 2 GiB worker. Before reading, the runner reflects the column types and samples the text columns' lengths from 1,000 rows (two cheap warehouse queries), then refuses a frame (or a declared sample) whose estimated memory exceeds this. The per-type costs are measured on the 2 GiB rig (`docs/site/architecture/perf-baseline.md`, "Width and the frame cap") and are deliberately never under: 1.1–1.6x the measured peak across the measured views. Admission runs the same two probes (plus the row count) and reserves rows × estimated bytes per row, or nothing for a frame this cap would refuse. `0` disables it (the row cap still applies); with both caps at `0` there is no count probe at all. |
| `RUN_MAX_SCAN_ROWS_ICEBERG` | *(unset — 2 × `RUN_MAX_SCAN_ROWS`, i.e. `3000000` at the default; the ratio is measured, see the perf baseline. Leave it unset, not empty: an empty value fails startup validation.)* | the same row guardrail for the **Iceberg** runner, which materialises the whole current snapshot (`scan().to_arrow()`) for both its expectations and its freshness scan-fallback. Probed by planning the scan's files and summing their manifest record counts — never a data read. (Deliberately **not** `scan().count()`: pyiceberg counts a merge-on-read task by materialising it, so counting to decide whether to materialise would perform the very read being refused.) On a table with unmerged row-level deletes the probe therefore over-counts, which is the correct direction — deleted rows are read before the deletes are applied, so they cost their memory too. Iceberg has its **own knob** because its measured ceiling is not Unity Catalog's — UC passed 1M and OOM-killed at 2M, Iceberg passed 2M — so one shared number would refuse a rung Iceberg is measured to survive. Leave it unset to inherit; set it to the Iceberg-measured value. `0` disables the cap *and* the probe. Iceberg targets **cannot** be sampled (the spec is refused at save time), so the over-cap message says "narrow the target", not "sample". |
| `RUN_ADMISSION_BUDGET_BYTES` | `1073741824` (1 GiB) | the budget the two caps above do **not** provide: a per-**worker-container** ceiling on how much dataset its prefork children may hold *at once*, claimed in Redis before a run materialises anything and released when it finishes. `RUN_MAX_SCAN_BYTES` bounds one run; four overlapping 1M-row flat-file runs each passing it still wanted ~3.1 GiB against a 2 GiB worker (`docs/site/architecture/perf-baseline.md`). 1 GiB = `RUN_MAX_SCAN_BYTES` × the CSV expansion factor, so an at-the-cap CSV read admits alongside cheap work while the heavier cap-bounded shapes (Parquet at the cap, a batch target, the UC frame lane at its frame cap) estimate above the budget and therefore run alone — which is what their measured peaks want on a 2 GiB worker. A run that does not fit is **re-queued, never failed**, and reports `queued_reason: awaiting_worker_memory` on `/runs` and `/runs/{id}/progress` so a waiting run is not mistaken for a running one. Pushdown lanes (Snowflake, and Unity Catalog when every expectation pushes down) hold no dataset and bypass this for their own batch — but **not** for a `comparison` check, whose two sides materialise in the worker on any datasource and are estimated from `COMPARISON_MAX_ROWS`. Sampled runs are estimated from the sample, not the object. **Fails open** — an unreachable Redis admits and logs `run_admission_store_unavailable`, per the ADR 0035 stance. `0` disables admission control completely. |
| `RUN_ADMISSION_EXPANSION_CSV` / `_PARQUET` / `_JSON` / `_DEFAULT` | `8.0` / `9.0` / `6.5` / `9.0` | measured store-bytes → worker-RSS expansion, used to turn the flat-file size probe into an estimate. The format is the one the run reads the file as, from its extension (`.pq` is Parquet; `.jsonl`/`.ndjson`/`.json` are JSON). JSON is lower per byte than CSV because JSON text is ~2.4× larger for the same rows. Raise them if your data is wider than the reference 6-column shape; the estimate is only ever used to decide whether to wait. |
| `RUN_ADMISSION_ROW_BYTES` | `1024` | bytes per row for the row-shaped estimates: a sampled flat-file read and comparison sides. Unity Catalog and Iceberg price rows by column type instead. |
| `RUN_ADMISSION_LEASE_SECONDS` | `1800` | how long a reservation survives without a release. An OOM `SIGKILL` never runs the release, so the **lease** — not the process — is what hands the budget back; set it above your longest expected run or a long run's own reservation expires under it. |
| `GX_CONTEXT_WAIT_SECONDS` | `30` | how long a check preview waits for another validation in the same API process before answering `503` ("try again"). GX keeps a process-wide context that a concurrent validation would replace mid-run, so one API process validates one check at a time; worker processes run one task each and never wait. |
| `RUN_ADMISSION_MAX_WAIT_SECONDS` | `600` | how long a run may be re-queued for memory before it proceeds anyway, logging `run_admission_timeout` at WARNING. Starving a run forever is worse than risking the read. **Keep it well under `STUCK_RUN_THRESHOLD_MINUTES`** (60 min) or the reaper will fail a run that is only waiting. `0` means never wait — the first refusal proceeds. |
| `RUN_ADMISSION_RETRY_SECONDS` | `15` | how often a deferred run re-attempts admission. |
| `DATASOURCE_QUERY_TIMEOUT_S` | `1800` | the wall-clock limit on **one query** DataQ sends a SQL datasource, applied through each engine's own mechanism: `statement_timeout` (PostgreSQL, Redshift), `max_execution_time` / `max_statement_time` (MySQL / MariaDB, picked per server), `query_max_run_time` (Trino, which includes time queued in a resource group), the query timeout (SQL Server), `job_timeout_ms` (BigQuery), `STATEMENT_TIMEOUT_IN_SECONDS` (Snowflake), `STATEMENT_TIMEOUT` (Unity Catalog / Databricks SQL), and a client-side poll limit that **cancels** the query (Athena). A query past it is cancelled and the check or run reports a timeout instead of holding a worker slot until the stuck-run reaper. A lower limit the datasource already gives DataQ's user (a PostgreSQL role or database setting, a MySQL global or MariaDB per-user limit, a Trino cluster limit, a Snowflake user or account setting, a Databricks warehouse or workspace setting) is kept; a Snowflake warehouse's own limit also still applies; on Redshift a lower per-user `statement_timeout` is not yet ([#2613](https://github.com/TheurgicDuke771/DataQ/issues/2613)). Keep it under `STUCK_RUN_THRESHOLD_MINUTES`. On Snowflake and Unity Catalog, a session that refuses the setting is logged (`query_limit_not_applied`) and runs without it. `1`–`86400`. |
| `UC_SQL_PUSHDOWN` | `true` | Unity Catalog runs the audited catalog expectations on the Databricks SQL Warehouse (worker memory flat, #1532). `false` restores the pre-#1532 read-into-pandas routing wholesale — the rollback lane for a dialect surprise. Suites with a declared sample always stay on the (sampled) frame. |
| `BATCH_PREVIEW_MAX_OBJECTS` | `2000` | object-count budget for the flat-file **batch-target preview** (`GET /suites/{id}/batch-preview`, [#1243](https://github.com/TheurgicDuke771/DataQ/issues/1243)) — this endpoint lists the live store **synchronously in the API process's threadpool**, so it needs a far tighter budget than the run path's own worker-scale `_BATCH_LISTING_MAX` (500,000, never a Settings knob — the run path is unaffected by this variable). Whichever budget (this one or `BATCH_PREVIEW_MAX_SECONDS`) is hit first ends the scan; the response then says `truncated: true` + `scanned: <n>` rather than raising, since a preview only ever needs to be a useful hint, not exhaustive. |
| `BATCH_PREVIEW_MAX_SECONDS` | `3.0` | wall-clock budget for the same preview — the object-count cap alone can't bound a store that is merely *slow* to enumerate (network latency, a very broad prefix); this is what actually limits how long the request holds an API thread regardless of how many objects that time bought. |
| `APPLICATIONINSIGHTS_CONNECTION_STRING` | unset | Azure Monitor / App Insights backend for spans + logs (observability, OTel — ADR 0010). |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | unset | generic OTLP/HTTP backend for spans + logs (#589) — any OTLP consumer (Tempo/Jaeger/Datadog/Collector); set alongside App Insights for parity, or alone for a non-Azure deploy. |
| `TELEMETRY_SINK` | `off` | product-usage telemetry sink (ADR 0050): `off` · `file` (JSON lines at `TELEMETRY_FILE_PATH`) · `otlp` (usage counter + log events through the exporters above). Nothing is recorded until the admin also opts in under Admin → Settings. |
| `TELEMETRY_FILE_PATH` | unset | required with `TELEMETRY_SINK=file`; the api and worker refuse to boot without it. |
| `OPENLINEAGE_URL` | unset | OpenLineage emission (ADR 0034, #758) — **dark by default**: unset ⇒ zero emission. Point at an OL receiver (Marquez, DataHub's OL endpoint) and every suite run emits START + terminal RunEvents with DQ facets (5s emit timeout, fail-open, no sample rows ever). Advanced transports via the library-owned `OPENLINEAGE__TRANSPORT__*` / `OPENLINEAGE_CONFIG`; `OPENLINEAGE_DISABLED=true` forces dark. |
| `WAREHOUSE_LINEAGE_ENABLED` | unset (`true`) | controls the daily `refresh_warehouse_lineage` sweep (ADR 0034, #858) — **on by default** since the 2026-09-06 ADR 0034 amendment; a principal lacking the Snowflake `ACCOUNT_USAGE` / UC `system.access` grants degrades per connection. Set `false` to opt a deployment out. Set in `containerapps.tf` (`local.worker_env`, shared with beat). Beat only *schedules* the sweep task; the **worker** is what actually executes it and reads this flag, so setting it on the api does nothing. |
| `LINEAGE_PROVIDER` / `MARQUEZ_URL` | unset | **leave unset** unless you run a lineage server. The reference stacks deliberately do **not** set them (#1086): Marquez is a dev-only compose profile and production is expected to bring its own catalog (ADR 0034). Set them only when pointing at a reachable OL-compatible server. Two failure shapes differ: an unreachable `MARQUEZ_URL` leaves the pull *configured but failing* (fail-soft, logged, pruning deliberately skipped for cross-source safety); **un-setting the provider is now handled** ([#1090](https://github.com/TheurgicDuke771/DataQ/issues/1090)) — the next daily `refresh_lineage_pull` tick sweeps the orphaned `source='marquez'` edges (logged as `lineage_pull_orphans_purged`; re-configuring re-pulls). A configured-but-broken provider (typo'd name, missing URL) deliberately does NOT purge. |
| `LINEAGE_STALE_AFTER_HOURS` | `48` | staleness window for the asset-view lineage-source banner (#1091): a warehouse lineage source last refreshed longer ago than this is flagged **stale**, independent of error/degraded — a refresh loop that silently stops must not render as healthy. `0` disables. |
| `LINEAGE_CLASSIFICATION_PROPAGATION` | `true` | a column whose **recorded** upstream column (column-level lineage) is tagged sensitive is masked too, on every read path (REST, MCP, alerts, incident evidence). Additive-only: never inherits `public`, and a column's own tag wins. `false` limits masking to each table's own tags. |
| `WAREHOUSE_LINEAGE_MAX_SEEDS` | `500` | seed cap for the Snowflake `GET_LINEAGE` per-seed traversal (#892) — the Enterprise-only top tier walks this many enumerated tables (ADR 0040 seam) per refresh, **two round trips each** (upstream + downstream), so it is a latency/cost bound. Overflow walks the first N in catalog order and logs `get_lineage_seeds_truncated`; `<=0` removes the bound. Ignored on Standard accounts (the tier is edition-gated) and by every other tier. |
| `WAREHOUSE_LINEAGE_MAX_COLUMN_SEEDS` | `300` | cap on the Snowflake `COLUMN`-domain `GET_LINEAGE` calls per refresh: one call per column of each table edge that has no column pairs yet (views and dynamic tables, which `ACCESS_HISTORY` never records). Measured at about a second per call on the reference account, so the default is a few minutes on the daily refresh. Overflow is noted on the lineage graph and logged. `0` turns the pass off. |
| `ASSET_INVENTORY_MAX_TABLES` | `2000` | per-connection cap on the #919 warehouse inventory sync (ADR 0040 — opt-in per connection via the `inventory_sync` config toggle); overflow syncs the first N in catalog order and logs `inventory_sync_truncated`. `<=0` removes the bound. UC connections need `SELECT` on `system.information_schema` (same grant class as the lineage pull's `system.access`). A failing sync is now **visible in the product**, not only in the worker log (#1104): the outcome is stamped on the connection (`inventory_sync_last_attempted_at` / `_last_error` / `_failing_since`) and the connections list shows an "inventory sync failing" badge with a classified reason — the grant-specific wording only when the enumeration query itself was rejected. `inventory_sync_connection_failed` still logs per tick for operators. |
| `POLL_STALENESS_ALERT_AFTER_S` | `1800` | workspace-wide dead-poll alert (#1052), **api-side**: the API lifespan loop alerts the workspace Teams/Slack/email channels when `max(last_polled_at)` over ALL orchestration connections exceeds this age — it fires precisely when the worker is too broken to alert for itself. `0` disables the loop. Set on the **api** (the worker value is ignored — deliberately: the check must not live in the process it monitors). |
| `key_vault_purge_protection` (OpenTofu var) | `false` (bring-up) | **`true`** for a hardened vault (irreversible). |
| Interactive API docs | served | **404 in prod** via the prod-docs gate (`ENVIRONMENT=prod`). |

### 2. Access you need

- **Azure subscription** — rights to create the resource group, Container Apps
  environment, PostgreSQL Flexible Server, Cache for Redis, Key Vault, and Application
  Insights + Log Analytics (Contributor on the RG/subscription); the frontend is a
  Container App too (no Static Web App since ADR 0028). **Plus** `User Access
  Administrator`/`Owner` to grant the managed identity a **custom get+list+set Key Vault
  role** (an RBAC role assignment — read+write so the app can persist/rotate connection
  credentials at runtime, but not the broader built-in Secrets Officer; #622).
- **Azure AD (Entra ID)** — `Application Administrator` (or Global Admin) to create the
  **two app registrations** (API + SPA) and **grant admin consent** for the API scope.
- **Subscription resource-provider registration** — the app's OpenTofu stack registers
  `Microsoft.App`, `Microsoft.Cache`, `Microsoft.KeyVault`, `Microsoft.Web` (see
  [rp.tf](terraform/azure/rp.tf)); register the PostgreSQL + monitoring providers
  (`Microsoft.DBforPostgreSQL`, `Microsoft.Insights`, `Microsoft.OperationalInsights`)
  yourself if the subscription has not used them (`az provider register -n <namespace>`).
  Registration needs subscription-level rights.
- **GitHub repo admin** — to set the Actions [secrets/vars](#github-config-the-workflow-reads)
  and create the OIDC **federated credential** (subject = the repo's `production`
  environment). The GHCR image push uses the built-in `GITHUB_TOKEN` (`packages: write`);
  the package must be **public** so Container Apps pulls it anonymously (ADR 0023).
- **Tooling** — **OpenTofu** (`tofu`; `brew install opentofu`) + the `az` CLI,
  authenticated to the subscription. Not Terraform — ADR 0024 amendment (2026-07-27).

### 3. Cloud prerequisites

DataQ is provider-agnostic by design — no cloud is baked into app code, and each
target sits behind the same seams (ADR [0010](../docs/site/adr/0010-provider-agnostic-infrastructure-seams.md) /
[0013](../docs/site/adr/0013-marketplace-distribution-and-anti-lock-in.md)). **Azure and AWS
are both supported today, at the same level** — neither is primary or a
fallback for the other; the choice is the deployer's. GCP remains planned.

#### Azure — supported today

- An Azure **subscription** + a region with quota for **1 Container Apps environment**,
  **1 PostgreSQL Flexible Server**, Cache for Redis, Key Vault, and App Insights + Log
  Analytics (the frontend is a Container App, not a Static Web App — ADR 0028).
  The stack creates the resource group, the Container Apps environment and the Postgres
  server on an empty subscription. Where free/trial caps mean they already exist and are
  shared with other workloads, set `create_shared_resources = false` to attach to them
  instead ([details](terraform/azure/README.md#using-existing-resources)); the app keeps
  its own database + role on the server — ADR [0024](../docs/site/adr/0024-app-deployment-infrastructure.md).
- The **resource providers** and **app registrations** from §2 registered/created.
- The **GHCR** backend package public. Then follow [One-time provisioning](#one-time-provisioning).

#### AWS — supported today

Live: ECS Fargate (api + worker + beat + frontend) · RDS for PostgreSQL · ElastiCache for
Redis · Secrets Manager (`SecretStore` impl) · CloudWatch + OpenTelemetry via ADOT/X-Ray
(observability) · Cognito behind the generic `get_current_user` OIDC contract · CloudFront
as the public HTTPS surface. Full prerequisites, IAM, and provisioning steps live in the
dedicated runbook: [`deploy/terraform/aws/README.md`](terraform/aws/README.md). See
[AWS deployment](#aws-deployment) below for the app-level equivalents of this guide's
Azure-specific settings.

#### GCP — planned (not yet available)

Not yet implemented. The seams map to: Cloud Run (api + worker) · Cloud SQL for
PostgreSQL · Memorystore for Redis · Secret Manager (`SecretStore` impl) · Cloud Logging +
OpenTelemetry · Identity Platform / an OIDC IdP behind `get_current_user`.

## Topology

```
Browser ─► dataq-app-frontend (Container App: nginx SPA, external ingress :8080)
              │  /api/* + /mcp + /healthz proxied same-origin (→ no CORS) to ↓
              ▼
        Azure Container Apps
          • dataq-app-api      (FastAPI image, INTERNAL ingress :8000 — not public)
          • dataq-app-worker   (same image, `celery -A ... worker` — task execution only)
          • dataq-app-beat     (same image, `celery -A ... beat` — the ONE schedule dispatcher,
                                min=max=1 replica, split out of the worker since #1811 so a
                                worker OOM can never take the scheduler down with it)
          • dataq-app-migrate  (Container Apps Job: `alembic upgrade head`)
              │
              ├─► Azure Database for PostgreSQL (DATABASE_URL)
              ├─► Azure Cache for Redis        (REDIS_URL)
              ├─► Azure Key Vault              (SECRET_STORE=azure_key_vault, managed identity)
              └─► Application Insights         (APPLICATIONINSIGHTS_CONNECTION_STRING)
        GitHub Container Registry (GHCR) — holds both images (ADR 0023)
          ghcr.io/theurgicduke771/dataq-{backend,frontend}:<tag> — public packages,
          so ACA pulls them anonymously (no registry credential on the apps/job).
```

api + worker run the **same** backend image ([backend/Dockerfile](../backend/Dockerfile),
build context = repo root). The frontend is **one generic nginx image**
([frontend/Dockerfile](../frontend/Dockerfile)) whose auth config + `/api` proxy
upstream are injected at **runtime** from env (ADR 0028) — the same image serves the
eval stack (`DATAQ_AUTH_MODE=otp` by default, #1150) and prod (`=oidc`).

## One-time provisioning

The stack creates the resource group, Container Apps environment and Postgres server, or
attaches to existing ones (see the
[stack README](terraform/azure/README.md#using-existing-resources)). Beyond that, this app needs:

1. An **ACA environment** + the three apps/job above (the backend image is on
   **GHCR**, not ACR — ADR 0023). The api/worker run `uvicorn …` / `celery …`;
   the migrate **job** runs `alembic upgrade head`. The `deploy/terraform/azure/` stack
   provisions all of this; the GHCR package must be **public** so ACA pulls it
   anonymously.
2. **Managed identity** on the api + worker + beat apps with a **custom get+list+set Key Vault
   role** (read+write but not the broader built-in Secrets Officer, so
   `DefaultAzureCredential` resolves `SECRET_STORE=azure_key_vault` for both reads and
   the connection-credential writes the API performs; read-only breaks
   connection-create-with-secret — #622).
3. **App env**: set the keys on the api + worker + beat apps (beat since #1811, split out of the
   worker). The **complete** env-var
   reference (every Settings key) is [../.env.app.example](../.env.app.example);
   the prod-specific *values* are in [deploy/.env.app.prod.example](.env.app.prod.example).
   Secret values (DB/Redis URL, App Insights, webhook URLs) are Key Vault-backed
   Container Apps secrets — never literals. The user-assigned managed identity
   needs `AZURE_CLIENT_ID` set so `DefaultAzureCredential` resolves it (#408).
4. **Frontend Container App** (`dataq-app-frontend`): the nginx image reverse-proxies
   `/api/*` + `/mcp` + `/healthz` to the api app same-origin (via its `DATAQ_API_UPSTREAM`
   env), so `CORS_ALLOW_ORIGINS` stays empty. If instead you split the SPA onto a different
   origin, set `CORS_ALLOW_ORIGINS` to it (the FastAPI CORS middleware turns on only
   when it's non-empty). The api uses **internal ingress over HTTP** with
   `allow_insecure_connections = true` — ACA's internal service-to-service pattern; nginx
   must proxy as **HTTP/1.1** (`proxy_http_version 1.1`) or ACA ingress returns `426`.
   > **⚠️ One-time cutover cleanup — disable ACA EasyAuth on the api.** If the api was ever
   > **linked as an Azure Static Web App backend** (the pre-ADR-0028 topology), Azure
   > auto-enabled Container Apps **built-in authentication (EasyAuth)** on it with the
   > `azureStaticWebApps` identity provider. After the SWA→Container-App cutover the SWA is
   > destroyed but that EasyAuth config is **orphaned** and 401s *every* request at the
   > ingress (including `/healthz` and valid Bearer tokens), because DataQ does its **own**
   > token validation (`fastapi-azure-auth`) and doesn't use EasyAuth. Turn it off once:
   > ```
   > az containerapp auth update -n dataq-app-api -g dataq-rg --enabled false
   > ```
   > It's durable (nothing in the IaC stack re-enables it — the old `staticwebapp backends link`
   > is gone). A fresh deploy that never had an SWA won't have EasyAuth, so this only applies
   > when cutting over from the SWA topology.
5. **Azure Monitor → ADF webhook** alert rule (Week-7 task) — targets the public
   **frontend** origin (`<frontend>/api/v1/orchestration/events/adf`, proxied to the
   internal api); configure after the first deploy. Per [ADR 0006](../docs/site/adr/0006-adf-webhook-authentication.md)
   the shared secret rides the URL as a `?token=` query param, so don't
   hand-assemble it (wrong host / stale token after rotation / missing `?token=`
   are easy to get wrong — #92).

   **Easiest path: the in-app webhook-config surface (#490).** Sign in as a
   workspace admin → **Admin → Integrations** to copy the ready-to-paste ADF
   URL (host + current `?token=` from Key Vault) and the Airflow URL. Set
   `PUBLIC_BASE_URL` so the generated host is the public origin (the deploy sets
   it to the frontend Container App host; empty falls back to the request host). Paste the ADF URL
   into the Action Group webhook field and turn **"Enable the common alert
   schema" ON** — the receiver keys off `schemaId=azureMonitorCommonAlertSchema`
   (#492): a fired alert acks `reconciling` and triggers an immediate targeted
   poll, so the failed run (with its true runId) lands in `pipeline_runs`
   within seconds. A legacy-format alert body would 422 instead.

   Or build it from the CLI (the live host + Key Vault secret):

   ```bash
   # Vars you already set for the deploy workflow + the vault name.
   RG=<AZURE_RESOURCE_GROUP>; API_APP_NAME=<API_APP_NAME>; VAULT=<key-vault-name>
   API_HOST=$(az containerapp show -n "$API_APP_NAME" -g "$RG" \
     --query properties.configuration.ingress.fqdn -o tsv)
   # ADF_WEBHOOK_SECRET_NAME (default 'adf-webhook-secret') is the Key Vault *key*.
   TOKEN=$(az keyvault secret show --vault-name "$VAULT" --name adf-webhook-secret \
     --query value -o tsv)
   printf 'ADF webhook URL: https://%s/api/v1/orchestration/events/adf?token=%s\n' \
     "$API_HOST" "$TOKEN"
   ```

   ⚠️ The printed URL **contains the shared secret**. Paste it straight into the
   Action Group webhook config; never commit it, and don't run this where the
   output is captured to a log (CI, `script`, screen-share). The secret has a
   single source of truth (Key Vault), so re-run after a rotation
   ([ADR 0006](../docs/site/adr/0006-adf-webhook-authentication.md) is a hard cutover).

   The token is placed in the URL **un-encoded**, and the receiver compares the
   *URL-decoded* `token` against the Key Vault value — so the webhook secret must
   be **URL-safe** (generate it as e.g. `openssl rand -hex 32`). If an existing
   secret contains reserved characters (`+` `/` `=` `&` `#` space), percent-encode
   the token in the pasted URL, or it will silently fail auth (401).

   The **Airflow** callback URL is the sibling endpoint but carries **no secret**
   — it's HMAC-signed in a header ([ADR 0007](../docs/site/adr/0007-airflow-callback-model.md)),
   with the signing key configured in the DAG snippet ([integrations/airflow/](../integrations/airflow/)),
   not the URL — so it's just `https://$API_HOST/api/v1/orchestration/events/airflow`.

## GitHub config the workflow reads

Set under repo **Settings → Secrets and variables → Actions**, and add a
federated credential for OIDC login (subject = this repo's `production`
environment).

**Secrets:** `AZURE_CLIENT_ID`, `AZURE_TENANT_ID`, `AZURE_SUBSCRIPTION_ID`
(OIDC app registration). The GHCR image push uses the built-in `GITHUB_TOKEN`
(`packages: write`) — no registry secret to set. Since ADR 0028 there is **no
`AZURE_STATIC_WEB_APPS_API_TOKEN`** — the frontend deploys as a Container App via
the same OIDC login.

**Variables:** `AZURE_RESOURCE_GROUP`, `API_APP_NAME`, `WORKER_APP_NAME`,
`BEAT_APP_NAME` (the celery-beat Container App, split out of the worker — #1811),
`FRONTEND_APP_NAME`, `MIGRATE_JOB_NAME`. No `VITE_AZURE_*` build values (the
frontend is configured at runtime, ADR 0028) and no `ACR_*` — the images live on
GHCR at fixed `ghcr.io/theurgicduke771/dataq-{backend,frontend}` paths.

## Going live

1. Provision the resources + set the secrets/vars above.
2. Run the **Deploy** workflow manually (`workflow_dispatch`) to validate end-to-end.
3. To deploy on every merge, uncomment the `push: branches: [main]` trigger in
   the workflow.

> **New Container App/ECS service? `tofu apply` FIRST, then the Deploy workflow.** The Deploy
> workflows only roll images onto resources that already exist — they never create infra. The
> `dataq-app-beat` Container App / `beat` ECS service (#1811) is the first instance of this: apply
> `deploy/terraform/azure/` and `deploy/terraform/aws/` on both clouds, set the new
> `BEAT_APP_NAME` repo variable (Azure; AWS derives the beat service name from its fixed
> `dataq-app-beat` family, same as the other services), **then** dispatch `deploy.yml` /
> `deploy-aws.yml` — dispatching first would `az containerapp update` / `ecs update-service`
> against a resource that doesn't exist yet and fail the deploy.

Migrations are additive/backward-compatible (CLAUDE.md), so the workflow runs
`alembic upgrade head` **before** rolling the apps — the running old code
tolerates the new schema. (This is exactly the dev-DB step that, when skipped,
500s the checks endpoint after a schema-adding deploy.)

Use an **immutable** `image_tag` per release — ACA caches a tag at the node, so a
same-tag rebuild won't be re-pulled on a new revision. Push-on-merge is
intentionally **off**; deploys are manual `workflow_dispatch`.

#### Docs site: release tags must be allowed to deploy Pages

The `github-pages` environment's deployment-branch policy admits `main` **and the tag
pattern `v*`** (added 2026-09-03 via
`gh api -X POST repos/<owner>/<repo>/environments/github-pages/deployment-branch-policies -f name='v*' -f type=tag`).
Without the tag policy a release tag still lets mike commit `docs/vX.Y.Z/` to `gh-pages`,
but the Pages deploy job is rejected and the live site never picks the version up. Re-add it
after any environment reset.

### Workspace membership: the next deploy must go through the workflow

The `workspace_members` migration and the code that reads it are on `main` in
separate steps and neither has rolled yet. The Deploy workflow runs
`alembic upgrade head` **before** it rolls images, so a normal deploy is safe in
either order. A hand-rolled image roll — `az containerapp update`, or a revision
rollback — ahead of the migration is not: the app would find no table.

The app degrades rather than failing (a missing table reads as "membership is not
enforced", with a `membership_table_missing` WARNING per process), so the
symptom is a log line, not an outage. Roll through the workflow anyway; the
fail-safe is a floor, not a plan.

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
  run did not publish (re-run it). If the tag's Pages deployment stalls,
  `gh workflow run docs.yml --ref main -f demo_only=true` redeploys the current `gh-pages`.

## Pre-deploy checklist

Confirm the change is *ready and green* before you push it to prod:

- [ ] **Everything intended is merged to `main`** and you're deploying that known SHA (blank
  `image_tag` → the immutable commit SHA).
- [ ] **CI is fully green** on that SHA — lint, format, type-check, **all unit + integration
  tests**, the security scans (Bandit / CodeQL / secret-scan / dependency-audit), and the
  frontend E2E. The local verification battery (the same gate) passes too — don't let CI be
  the first feedback loop.
- [ ] **Docs are up to date** for what's shipping — `CLAUDE.md` §13 headline + `docs/progress.md`
  ticked; an **ADR** for any significant decision; the **env-var reference** + this deploy
  guide for any new config; and **user docs** for any new user-facing feature.
- [ ] **DB migrations are safe** — additive/backward-compatible (nullable `ADD COLUMN` / new
  table; no `DROP`/rename/`NOT NULL`-without-default in the same PR as the code that needs
  it), `upgrade` **and** `downgrade` tested locally. The workflow runs `alembic upgrade head`
  **before** rolling the apps, so old code never sees a missing column — you just confirm the
  revision is safe. *Note:* an `ALTER` on a hot table (`runs` / `results` / `pipeline_runs`)
  can block on a live-worker lock and hang the migrate job (#605); recovery + root-cause
  hardening are in [#708](https://github.com/TheurgicDuke771/DataQ/issues/708).
- [ ] **Migration-specific pre-deploy steps have been run.** Some revisions need a manual step
  against the live database *before* the migrate job runs, and that step lives in the
  **migration's own docstring** — not here, because it is revision-specific and would rot if
  duplicated. Before deploying, list the revisions that are pending on prod
  (`alembic current` vs `alembic heads`) and read each one's docstring in
  `backend/alembic/versions/` for a **`MANDATORY PRE-DEPLOY`** section; run what it says and
  confirm the result is clean. First instance: **`7d25617cfaf0`** (users nullable
  `aad_object_id` + unique `lower(email)`, #735) requires a duplicate-email audit — if it
  finds duplicates, the index creation fails and the migrate job aborts, so resolve them
  first.
- [ ] **Distribution compliance is automatic — just confirm it ran.** Both images carry
  `/THIRD-PARTY-NOTICES.md` (the frontend also serves it at `/third-party-notices`), and on a
  release tag `publish-images.yml` attaches the notices plus a Syft SPDX SBOM per image to the
  GitHub Release. The licence gate (`scripts/check-licenses.py`, CONTRIBUTING rule 40) is part
  of the CI run above and of the backend image build; see
  `docs/site/security/compliance/third-party-notices.md`.
- [ ] **Config + secrets are in place** — the required GitHub env/vars and Key Vault secrets
  (see the [prerequisites](#before-you-deploy-production-prerequisites) above), especially any
  new key this release reads.

### Post-deploy smoke checklist

After the workflow is green, confirm the app is actually **healthy and fully functional** —
don't stop at HTTP 200s. Work top-down:

- [ ] **It's up & reachable** — `GET /healthz` → 200; the SPA root and a deep link load.
- [ ] **A user can sign in** — complete the Azure AD SSO flow end-to-end and land on the
  dashboard as a real user (not just the login screen).
- [ ] **The UI renders correctly** — walk the key pages (Dashboard, Connections, Suites,
  Results, Profile, Admin) and confirm they render with data and **no console / network
  errors**, on **desktop *and* mobile** viewports. (The `ui-tester` agent automates this.)
- [ ] **Every high-level capability works end-to-end** — spot-check the core flows, e.g.:
  add/edit a connection and **test** it; author a check; **trigger a run** and see live
  progress → results → (redacted) failing samples; view dashboard trends; a schedule; an
  alert delivered; the **MCP tools** answer for an AI client. If a release touched a specific
  area, exercise that area harder.
- [ ] **Auth + guards hold** — unauthenticated API and MCP requests are rejected (`401`), and
  no Swagger/OpenAPI content is served publicly: `/docs`, `/redoc`, `/openapi.json` on the
  public origin return the **SPA's `index.html`** (the frontend nginx catch-all — they are not
  proxied paths since the ADR 0028 §5 cutover, so a `200` with the SPA shell is the expected
  result, NOT Swagger UI or a JSON schema). The API's own prod-docs gate (`ENVIRONMENT=prod`
  → `404`, #170) still applies on its internal ingress, which is unreachable from outside.
- [ ] **Infra rolled cleanly** — api / worker / **beat** / frontend are each independently on the
  **deployed tag** (not the old image — check each app's SHA separately, not just the workflow's
  exit code: the #1361 lesson is that a service which never starts is invisible to a smoke that
  only probes the public surface), the migrate job execution is `Succeeded`, Celery beat starts
  clean (#405/#407, now on its own `dataq-app-beat` app since #1811)
  and orchestration polling reads Key Vault (#406/#408), and App Insights shows no post-roll
  errors.
- [ ] **One-time app-level backfills for this release have been run.** Not every data fix is a
  migration — some are idempotent Python scripts under `backend/scripts/` that only need
  running once, after the code lands, against the live app's DB. First instance: **#1772**
  (`python -m backend.scripts.redact_stale_incident_evidence`) — masks `Incident.evidence`
  snapshots stored before the build-time redaction fix; safe to re-run, safe to run more than
  once across a multi-cloud deploy. Second: **#2112**
  (`python -m backend.scripts.clear_misprobed_dmf_capability`, dry run; add `--apply` to
  write) — clears the false "DMF unavailable" the old probe stored on Snowflake connections
  so they read "not yet tested" until their next connection test; never contacts Snowflake,
  idempotent. Check each release's PR description for whether one of these is needed.
- [ ] **Email OTP mailer, if `AUTH_EMAIL_*` is set** — as a workspace admin, `POST
  /api/v1/admin/auth-email/test` (#737) and confirm the test message actually lands in your
  inbox. A non-2xx response names the failing stage in `error.detail.stage` (`connect` / `tls`
  / `auth` / `send`) — cheaper to catch here than at the first real sign-in attempt:
  ```bash
  # $FE from the reachability probes below; $TOKEN from `az account get-access-token
  # --resource api://<api-client-id>` (see Operational notes) for an admin user.
  curl -s -X POST -H "Authorization: Bearer $TOKEN" $FE/api/v1/admin/auth-email/test | jq
  ```
- [ ] **(Optional, deeper)** run the live-smoke lane (`frontend/e2e-live/` gated on
  `E2E_LIVE_BASE_URL` + `e2e_smoke.py` `DATAQ_BEARER` mode, #531) and the MCP 4-query protocol
  smoke for an authenticated end-to-end pass.

**Quick reachability + auth probes** (no token — a `401` *is* the pass for an auth-gated
route; everything is the public **frontend** host since the api has no public ingress, ADR
0028 §5):

```bash
FE=https://<your-frontend-fqdn>   # e.g. az containerapp show -n dataq-app-frontend -g dataq-rg \
                                  #        --query properties.configuration.ingress.fqdn -o tsv
curl -s -o /dev/null -w "healthz         %{http_code}\n"        $FE/healthz       # 200
curl -s -o /dev/null -w "api (auth)      %{http_code}\n"        $FE/api/v1/me     # 401
curl -s -o /dev/null -w "mcp GET         %{http_code}\n"        $FE/mcp/          # 401  NOT 421
curl -s -o /dev/null -w "mcp POST        %{http_code}\n" -X POST -H "content-type: application/json" $FE/mcp/  # 401  NOT 421
curl -s -o /dev/null -w "openapi (gated) %{http_code}\n"        $FE/api/v1/openapi.json  # 404
# NOTE: probe the gate on the API path. Bare $FE/openapi.json returns 200 — that's the
# SPA catch-all serving index.html (nginx serves the shell for any non-proxied path
# since the ACA cutover), not a leaked schema.

# api + worker + beat rolled to the deployed tag?
az containerapp revision list -n dataq-app-api    -g dataq-rg --query "[?properties.active].properties.template.containers[0].image" -o tsv
az containerapp revision list -n dataq-app-worker -g dataq-rg --query "[?properties.active].properties.template.containers[0].image" -o tsv
az containerapp revision list -n dataq-app-beat   -g dataq-rg --query "[?properties.active].properties.template.containers[0].image" -o tsv
```

> A `421 Misdirected Request` on `/mcp/` (instead of `401`) is a specific known failure —
> FastMCP's DNS-rebind **Host guard** rejecting the nginx-proxied Host (regressed by the
> fastmcp 3.4.3 bump, fixed via `build_mcp_app(allowed_hosts=…)`; see
> [#706](https://github.com/TheurgicDuke771/DataQ/issues/706)).

## Incident: a migration that hangs, and takes prod reads with it

**This happened** (2026-07-10, deploy run 29069821010) and is the reason for the
`lock_timeout` and `/readyz` below. Know the shape, because the symptom does not
look like a database problem.

**Symptom.** The migrate job sits in `Running`. Meanwhile authenticated requests
start timing out (>25s) — not erroring, *hanging*. `/healthz` stays **green**
throughout, because it only proves the process is alive.

**Cause.** A migration needing `ACCESS EXCLUSIVE` (any `ALTER TABLE`) queues
behind a long-lived lock holder from the running apps. In Postgres a *queued*
exclusive lock blocks **all new readers** — so one waiting DDL statement stalls
every request touching that table. Worse: killing the ACA job execution does not
kill the Postgres backend. It stays as a zombie, still queued, still blocking, and
a retry simply queues behind it.

**Remediation, in order:**

```bash
# 1. Confirm it: anything waiting, and what holds the lock it wants.
psql "$DATABASE_URL" -c "
  SELECT pid, state, wait_event_type, left(query, 60) AS query, age(clock_timestamp(), query_start) AS age
  FROM pg_stat_activity WHERE state <> 'idle' ORDER BY query_start;"

# 2. Stop the migrate job execution (does NOT clear the backend).
az containerapp job execution list -n dataq-app-migrate -g dataq-rg -o table
az containerapp job stop -n dataq-app-migrate -g dataq-rg --job-execution-name <name>

# 3. Clear the zombie backend. Terminate the specific pid…
psql "$DATABASE_URL" -c "SELECT pg_terminate_backend(<pid>);"
# …or, if that is not enough, restart the server (what actually recovered it):
az postgres flexible-server restart -n <server> -g dataq-rg

# 4. Re-run migrate. It took 16s once unblocked.
```

**What is in place now, so this should fail fast instead:**

- `lock_timeout = 15s` on the migration engine (`backend/alembic/env.py`). A
  contended migration now aborts loudly rather than queueing and degrading
  readers. Longer than the app's 5s because a migration is rarer and more
  important, and may legitimately wait out a brush.
- `GET /readyz` exercises a real DB read with a 2s `statement_timeout`, so a read
  degradation is *visible*. `/healthz` stays liveness-only on purpose — a
  liveness probe that fails on a DB blip gets the container killed, which cannot
  fix a database and turns degradation into an outage.
- `transaction_per_migration` in `env.py`, so a revision can set
  `transactional_ddl = False` and use `CREATE INDEX CONCURRENTLY` rather than
  taking a write-blocking lock on a hot table.

**Still your judgement:** migrations touching hot tables (`connections`, `runs`,
`results`, `checks`) deserve an off-peak window or a quiesce. `lock_timeout` turns
a hang into a failed deploy — better, but still a failed deploy.

## AWS deployment

DataQ runs as a **fully independent, live deployment on AWS** (since 2026-08-15) —
a peer to the Azure deployment above, not a fallback or a secondary copy of it.
Everything Azure-specific above has an AWS counterpart behind the same app seams
(ADR 0010/0013/0028) — no app code differs between the clouds.

- **Infra runbook:** [`deploy/terraform/aws/README.md`](terraform/aws/README.md) —
  the OpenTofu stack (ECS Fargate api/worker/beat/frontend + migrate task, RDS,
  ElastiCache, Cognito, Secrets Manager, CloudFront→ALB ingress, SES alerts, ADOT
  sidecars → X-Ray), the apply recipe, the state-encryption rules, and the
  `-replace` procedure for rolling task-definition changes.
- **Deploy workflow:** [`deploy-aws.yml`](../.github/workflows/deploy-aws.yml)
  (`workflow_dispatch`) — build → GHCR (`aws-<sha>` tags) → migrate RunTask gated
  on exit 0 → ECS rolls verified against the primary deployment's image → optional
  CloudFront smoke.

The AWS-shaped values for the production-prerequisites table above (all set by the
Terraform, listed here so the table's Azure values aren't mistaken for the only shape):

| Setting | AWS value |
|---|---|
| `SECRET_STORE` | `aws_secrets_manager` + `AWS_SECRETS_MANAGER_PREFIX` (default `dataq/`) — reads/writes Secrets Manager under the prefix via the **ECS task role**; no stored credential. Datasource credentials land as `<prefix>/conn-<type>-<qualifier>-<env>-<shortid>`, same naming convention as Key Vault. |
| OIDC (backend) | `OIDC_ISSUER` = the Cognito pool issuer, `OIDC_AUDIENCE` = the SPA client id — the provider-neutral `OidcBearerScheme` (ADR 0026 amendment); Cognito access tokens carry no `email`, resolved via the userinfo endpoint (#1346). |
| OIDC access gate | `OIDC_ALLOWED_EMAILS` / `OIDC_ALLOWED_DOMAINS` (#1386) — who may hold a DataQ account on the generic-OIDC path. Empty = **no app-side gate**: every identity the issuer will mint a token for is auto-provisioned, so the IdP's registration policy becomes DataQ's. That state is logged at WARNING (`auth_oidc_no_signup_allowlist`) on every boot. Checked on every request, so removing an address also revokes an existing account. Unlike the OTP allowlist it defaults to open, because a fail-closed default would lock an existing workspace out on a routine image bump — the primary gate is the IdP (`allow_admin_create_user_only` on the Cognito pool). |
| Frontend auth | `DATAQ_AUTH_SCOPE="openid email profile"` (#1347 — Cognito rejects `offline_access`) and `DATAQ_AUTH_LOGOUT_STYLE=cognito` (#1364 — Cognito's non-conformant `/logout`). |
| `REDIS_URL` | `rediss://…?ssl_cert_reqs=required` (ElastiCache TLS; the app also defaults the parameter when absent — #1363). |
| `RATE_LIMIT_XFF_TRUSTED_HOPS` | `3` (CloudFront → ALB → nginx each append to `X-Forwarded-For`). |
| Email alerts | SES via `alert_email` (sender) / `alert_email_to` (recipients) Terraform vars — sandbox identities need a one-time verification click each (#1368). |
| Observability | `OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318` → ADOT sidecar → X-Ray traces + CloudWatch OTel logs (#1369); container logs in CloudWatch `/dataq-app/*`. |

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
  encrypted (AES-GCM / PBKDF2); the passphrase lives in the gitignored
  `deploy/terraform/azure/terraform.tfvars`. It **cannot be revoked and cannot be re-minted** —
  losing it makes `terraform.tfstate` unrecoverable, which is worse than the plaintext exposure
  encryption removes. **Keep a second copy off the machine.** Full note, including what this does
  and does not protect against, in [terraform/azure/README.md](terraform/azure/README.md).
- **Env vars set out-of-band must be reconciled back into the stack (#1086).** The Deploy
  workflow is `az`-only — it never runs `tofu` — so it is easy to set a container env var
  with `az containerapp update` and never land it in `containerapps.tf`. When that happens
  the stack silently stops describing production, and **the next `tofu apply`, for any
  unrelated reason, deletes the var.** This has already bitten once: `LINEAGE_PROVIDER`,
  `MARQUEZ_URL` and `WAREHOUSE_LINEAGE_ENABLED` were live but absent from the stack.
  - Treat `az containerapp update --set-env-vars` as a **temporary** measure only, and
    land the same change in `containerapps.tf` in the same session.
  - Before any apply, read the plan with `tofu show -json` and diff the env **name sets** —
    the azurerm provider renders the `env` block **positionally**, so the human-readable
    plan looks like a large shuffle and hides what actually changes. Rendered plans have
    misread this drift before.
  - `tofu plan` returning `No changes` is the check that the stack is still truthful. Run
    it periodically, not only when you intend to apply.
- **Restart dependent Container Apps after a shared-Postgres delete/recreate** —
  the DB host is injected as a start-time secret snapshot, so every dependent
  revision must be restarted or it keeps resolving the old/dead host.
- The resource group, Container Apps environment and Postgres server are **referenced,
  never destroyed** by the stack (free/trial caps one of each — ADR 0024).
- `key_vault_purge_protection` is off by default (so a destroy/re-apply can reuse the vault
  name); set it **true** for a hardened production deployment (irreversible). Every secret the
  vault holds (PATs, SAS tokens, webhook secrets) is rotatable, so with it off,
  accidental-delete recovery is a re-mint, not data loss.
- **Azure CLI is pre-authorized on the API scope** (`azuread_application_pre_authorized.azure_cli_on_api`
  in `terraform/azure/sso.tf`): operators mint API bearers non-interactively with
  `az account get-access-token --resource api://<api-client-id>` (live smoke,
  `e2e_smoke.py` `DATAQ_BEARER` mode, MCP clients). The signed-in Azure user must
  still exist in DataQ's user model to see anything (suite-scoped authz applies as
  normal — a token for an unknown/unshared user reads an empty workspace). The
  grant was first applied manually via Graph on 2026-07-03; if your state predates
  it, `tofu import` the existing grant instead of recreating:
  `tofu import azuread_application_pre_authorized.azure_cli_on_api <api-application-object-id>/preAuthorizedApplication/04b07795-8ddb-461a-bbee-02f9e1bf7b46`.
  Interim posture per [ADR 0026](../docs/site/adr/0026-auth-api-keys-and-principal-seam.md)
  (DataQ-issued API keys) — build deferred to post-v1 (decided 2026-07-03).
- **Workspace-admins are superusers over every suite** ([ADR 0027](../docs/site/adr/0027-suite-permission-model-workspace-admin.md) / #482):
  anyone in `WORKSPACE_ADMIN_EMAILS` can read **all** suites' results — including
  failing-row samples (`results.sample_failures`), the one place PII/PHI lands —
  and manage/delete any suite. **Keep the allowlist minimal.** For a **PHI / regulated
  deployment**, treat the data-access audit trail (`GET /api/v1/admin/audit-events`,
  documented in [Security & data handling](../docs/site/security/overview.md#authentication--access))
  as a **prerequisite before granting broad workspace-admin** — this access breadth
  raises the bar.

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
because `kombu[redis]` caps `redis<6.5`) is a different thing.
