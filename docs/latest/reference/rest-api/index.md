# REST API

DataQ's REST API is the same surface the web UI uses — versioned under `/api/v1`, with the
same per-suite authorization. Use it for scripting, CI integration, or your own tooling.

## Base URL & auth

The API has no public ingress of its own; reach it **through the frontend host**, which
proxies `/api` same-origin (ADR 0028 §5):

```
https://<your-frontend-host>/api/v1/...
```

Authenticate with a **personal access token** (mint one in the UI → Profile → API keys, see
[API keys](../guides/api-keys.md)) as a Bearer token:

```bash
BASE=https://<your-frontend-host>/api/v1
TOKEN=dq_live_xxxxxxxx   # keep it out of shell history / source

curl -s -H "Authorization: Bearer $TOKEN" $BASE/me
```

A PAT acts **as its owning user** — every call is scoped by the same two axes as the UI: your
**workspace role** (`admin | member | viewer`, ADR 0033) and your per-suite `view`/`edit`
grants. Both resolve per request, so a role change or a revoked share applies to keys you
already hold, on their very next call. Unauthenticated requests get `401`; an authenticated
call your role doesn't permit gets `403`. (The interactive Swagger/OpenAPI docs are disabled
in production — this page is the reference.)

## Conventions

- **Versioning:** all endpoints are under `/api/v1`.
- **Errors:** a JSON envelope — `{"error": {"code": "...", "message": "...", "detail": {...}}}` —
  with a conventional HTTP status (`401` auth, `403` forbidden, `404` not found / hidden,
  `422` validation, `409` conflict, `429` rate limited, `502` datasource unreachable).
  Named codes worth knowing: `rate_limited` (see below), and `credential_redirect` on
  `PATCH /connections/{id}` — see [Connections](#connections).
- **Rate limiting (ADR 0035):** every surface is throttled per minute — authenticated
  requests per API key, unauthenticated per client-IP **prefix** (IPv4 /24, IPv6 /64 by default — machines on one allocation share a budget). Over the limit returns `429` with
  `code: "rate_limited"`, `detail.retry_after_seconds` (1–60), and a matching `Retry-After`
  header (plus `X-RateLimit-Limit` / `X-RateLimit-Remaining`). Back off for that many seconds.
- **Paging:** the lists of runs (`/runs`), pipeline runs (`/pipeline_runs`) and incidents
  (`/incidents`) page by `limit` and `offset`, and report the whole list in `X-Total-Count`.
  A large `offset` costs in proportion to itself, since the database walks and discards every
  skipped row. For deep or programmatic paging, send the **`X-Next-Cursor`** header of a
  response as `cursor` on the next request (instead of `offset`; both together is a `422`
  with `code: "cursor_with_offset"`). The header is present while there are more rows and
  absent on the last page. Every page then costs the same however deep it is: about 1 ms at
  500,000 runs, against about 80 ms for the same page by `offset`. Take `X-Total-Count` from the
  first page: a page asked for by cursor does not carry it, so it is not counted again. A cursor is opaque, belongs
  to the list it came from, and does not carry your filters, so send the same ones with each
  page. A malformed or foreign cursor is a `422` with `code: "invalid_cursor"`. A row takes its
  timestamp when its transaction starts, so a row that commits after your cursor has passed its
  timestamp can be missed. Incidents sort
  by `last_seen_at`, which moves when an incident breaches again: while you page, an incident
  that jumps ahead of your cursor can be missed, and none is returned twice (by `offset`, a
  move shifts every row behind it, so rows repeat as well as go missing). The MCP tools keep
  their `limit`/`offset` and `since_hours`/`until_hours` windows.
- **IDs** are UUIDs. Timestamps are ISO-8601 UTC.

## Endpoints

### Identity & sign-in

| Method | Path | What |
|---|---|---|
| GET / PATCH | `/me` | The current user + `role` (`admin` / `member` / `viewer`) + `is_workspace_admin`; PATCH updates `display_name`. |
| GET | `/me/access-summary` | The caller's suite access, counted server-side: `total_visible`, `counts_by_level` (`owner` / `admin` / `edit` / `view`) and the suites they `owned`. For a workspace admin every suite they did not create counts as `admin`, shared or not. |
| POST | `/me/api-keys` | Mint a PAT (plaintext returned **once**). |
| GET | `/me/api-keys` | List your keys (metadata only, never the token). |
| DELETE | `/me/api-keys/{id}` | Revoke a key. |
| POST | `/auth/otp/request` · `/auth/otp/verify` | Email-OTP sign-in (ADR 0032): request a code, redeem it for a `dq_sess_` cookie session. Uniform responses — never confirms whether an address is enrolled. |
| POST | `/auth/logout` | Revoke the OTP session server-side. |
| GET | `/users/search` | Find a user by name/email (for sharing). Viewer results are edit-clamped. |

### Connections

| Method | Path | What |
|---|---|---|
| GET / POST | `/connections` | List / create a connection. |
| GET / PATCH / DELETE | `/connections/{id}` | Read / update / delete. |
| POST | `/connections/test` | Test an **unsaved draft** connection — nothing is persisted. |
| POST | `/connections/{id}/test` | Test live connectivity. |
| POST | `/connections/{id}/reauth` | Test a new credential, then rotate it in. |
| GET | `/connections/{id}/versions` | Config-change history (ADR 0020 snapshots — never credentials). |
| GET | `/connections/{id}/browse/catalog` | Unity Catalog: one level of catalogs → schemas → tables; Snowflake, Iceberg and the generic SQL engines (PostgreSQL, MySQL, Trino, SQL Server, Athena, Redshift, BigQuery): schemas → tables (`?catalog=&schema=&limit=`). |
| GET | `/connections/{id}/browse/files` | ADLS Gen2 / S3 only: the folders and files directly under `?prefix=` in the connection's container/bucket. |

**Roles (ADR 0033).** Connections are shared infrastructure holding credentials, so the gates
here are the sharpest in the API: **create, update, delete, re-auth and the unsaved-draft
`POST /connections/test` are Admin-only**; the saved-connection `POST /connections/{id}/test`
is Member+, as are the two `browse/*` listings (they open the datasource with the stored
credential, and a Member is exactly who points a new suite at a connection); list and read are
open to any authenticated user (responses carry `has_secret`, never secret material). A Member's PAT hitting `POST /connections` gets `403` regardless of
any suite grant — the two axes are independent.

**Tested before saved.** `POST /connections`, a `PATCH` that changes `config`, `secret`
or `catalog_secret`, and `POST /connections/{id}/reauth` run the connection's test first. On
failure they return `422` with `error.code` `connection_test_failed_on_save` and write nothing —
no row, no credential, and a re-auth leaves the stored credential in place. The message is the
same classified, secret-free reason `POST /connections/{id}/test` gives. Send `"skip_test": true`
in the body to save without the test (for a store the API cannot reach at authoring time); the
audit event records `connection_test: "skipped"` (otherwise `"passed"`, or `"not_required"` for
a rename or an `inventory_sync`-only change). A re-auth sent with `skip_test` answers
`{"ok": true, "tested": false}`.

`PUT /admin/llm` likewise live-tests an **enabled** provider config (the `POST /admin/llm/test`
probe) before saving it and returns `422` `llm_test_failed_on_save` if the test fails; a config
saved with `enabled: false` is not tested, so a broken provider can always be switched off.

**Browsing.** Both `browse/*` listings return **names only** — no credential, no cell
value — one level per call. `limit` defaults to 200 (max 500); a level holding more than that
comes back with `truncated: true`, so the list is a prefix of the level, never presented as all
of it. Catalog entries carry `selectable: false` when the name is not a plain SQL identifier
(DataQ cannot target it, so it is shown but not pickable). A `prefix` with a control character,
backslash, leading `/`, or an empty/`.`/`..` segment is refused with `422 browse_input_invalid`;
a listing failure is `502 browse_failed` with a classified, secret-free `detail.reason`.

**Credential health.** Each datasource connection in `GET /connections` carries a
`credential_health` object — `status` (`healthy` / `failing` / `unknown` / `not_applicable`),
`consecutive_auth_failures`, `last_auth_success_at`, `last_auth_failure_at` and a classified
`last_error`. It is derived from real use (runs, dry-runs, profiles and
`POST /connections/{id}/test`), never a periodic probe, and only a credential **rejection**
moves it: a missing grant, an unreachable host and a bad table name leave it untouched.
`unknown` means a stored credential has not been used yet and is never reported as `healthy`.
`not_applicable` means the connection authenticates with no credential (GCS `auth_type:
anonymous`, Trino `auth_type: none`, an Iceberg catalog with no secret): there is nothing to
observe, so it is neither a fault nor `unknown`. It is derived from the auth mode on each read,
never stored.
Orchestration connections carry `null` here — theirs is the poll health above.
`GET /admin/health` returns the same shape for every datasource connection at once, worst
status first.

**Moving a connection to a new host.** A `PATCH` that changes a field deciding *where* the
credential is sent — `account` (Snowflake), `account_url` / `auth_type` / `tenant_id` / `client_id` (ADLS), `endpoint_url` (S3, dbt),
`workspace_url` (Unity Catalog), `catalog_uri` / `warehouse` / `properties` /
`secret_property` (Iceberg),
`base_url` (Airflow), `artifacts_uri` (dbt), `host` / `port` (the generic SQL engines — plus
`sslmode` / `ca_bundle` / `auth_type` on Trino, `auth_type` / `tenant_id` / `client_id` /
`ca_bundle` / `driver` on SQL Server, `region` / `work_group` / `s3_staging_dir` on Athena) — must re-supply that credential in the same
request. Otherwise it returns `422` with `code: "credential_redirect"` and
`detail.required` naming what to send. A stored credential is never forwarded to a
destination the caller changed.

### Notification channels

A reusable Teams/Slack/email/generic-webhook destination, defined once and referenced from any
number of suites — the destination only; per-suite `alert_on`/enabled stays on
`/suites/{id}/notifications` (under Suites & checks below).

A `webhook` channel posts an HMAC-SHA256-signed JSON body (header `X-DataQ-Signature`) to an
admin-supplied `webhook_url` — the vendor-neutral way to reach PagerDuty, Opsgenie, ServiceNow,
Jira, or a self-hosted receiver with no per-vendor code. The destination URL must be `https` and
must not resolve to a private, loopback, or otherwise internal address (an SSRF guard, checked
both when the channel is saved and again before every send). DataQ generates the signing key —
it is returned in the response body **exactly once**, at creation (or at rotation via
`regenerate_hmac_secret: true` on `PATCH`), and is never retrievable again after that.

A `webhook` channel may also carry an optional `payload_template` — a JSON object reshaping the
generic alert body for a specific receiver (a PagerDuty Events-API shape, an Opsgenie/ServiceNow/
Jira payload) — and an optional `auth_header_name` + `auth_header_value` pair, an extra header
some receivers want beside the signature. A template's `{{field.path}}` placeholders resolve by
key lookup only against the same fields the generic payload already carries; there is no
expression language, so a template can rename or select what's there but never reach a field
that isn't. `auth_header_value` is write-only, same as every other channel credential. Leaving
both unset keeps the channel sending the plain generic payload with no extra header — the
pre-template behavior, unchanged.

`payload_template` is stored as plain JSON, not a SecretStore-backed credential — but a template
commonly has nowhere else to put a receiver's static routing/integration key than as a literal
value in the JSON, so `GET`/`LIST` only ever include it for a workspace **Admin** caller; every
other authenticated user gets `has_payload_template` (a presence-only boolean) instead, the same
shape already used for genuine secrets. Put any real credential in `auth_header_value` instead —
it's encrypted at rest and never echoed back to anyone. Changing `webhook_url` on a channel that
already has a stored auth header requires re-supplying `auth_header_value` in the same request
(`422 channel_credential_redirect` otherwise) — silently repointing the destination must never
carry a stored credential to a URL the caller didn't just prove they still control.

| Method | Path | What |
|---|---|---|
| GET / POST | `/notification-channels` | List / create a channel. |
| GET / PATCH / DELETE | `/notification-channels/{id}` | Read / update / delete (refused with `409 channel_in_use` while any suite still references it). |
| GET | `/suites/{id}/notification-channels` | List a suite's linked channels. |
| PUT / DELETE | `/suites/{id}/notification-channels/{channel_id}` | Link / unlink a channel (linking is idempotent — relinking is a no-op, not a conflict). |
| POST | `/suites/{id}/notifications/promote` | Admin only. Move a suite's legacy inline destination (`teams`, `slack` or `email`) into a new channel linked to that suite. `409 nothing_to_promote` when the suite has no such value. |

**Roles.** Same split as connections: create/update/delete are **Admin-only** (a webhook URL is
a credential); list/read are open to any authenticated user (`has_webhook` only, never the
URL); linking/unlinking a suite follows that suite's own `view`/`edit` grant.

### Suites & checks

| Method | Path | What |
|---|---|---|
| GET / POST | `/suites` | List / create a suite. |
| GET / PATCH / DELETE | `/suites/{id}` | Read / update / delete. |
| GET / POST | `/suites/{id}/checks` | List / add checks. |
| GET / PATCH / DELETE | `/suites/{id}/checks/{cid}` | Read / update / delete a check. `PATCH` with `{"enabled": false}` switches it off (kept with its history, left out of runs); `true` switches it back on. |
| POST | `/suites/{id}/checks/dryrun` | Preview a check against live data (no persistence). |
| POST | `/suites/{id}/checks/{cid}/snooze` · DELETE to clear | Snooze a check's alerts for N hours. |
| GET | `/suites/{id}/checks/{cid}/versions` · POST `…/versions/{n}/restore` | Version history + restore (restore mints a new version). |
| GET | `/suites/{id}/checks/{cid}/history` | Result history for the trend view (`metric_value` over time). |
| GET | `/suites/{id}/checks/{cid}/baseline` · POST `…/rebaseline` | Read / drop a monitor baseline (schema drift, PII drift, anomaly); the following runs rebuild it. |
| GET | `/suites/{id}/export` · POST `/suites/import` | Portable suite document (env promotion) — see [Suite document](suite-document.md). |
| POST | `/suites/validate` | Run every import gate on a document and report all problems; creates nothing. |
| POST | `/suites/{id}/apply` | Apply a document onto an existing suite (checks matched by name; `prune` deletes the rest), or report its drift. Idempotent. |
| POST | `/suites/{id}/checks-bulk/delete` · `…/snooze` · `…/unsnooze` · `…/thresholds` · `…/enabled` | Act on many checks at once — all-or-nothing. `…/enabled` takes `{"check_ids": […], "enabled": true \| false}`; its `affected` counts only the checks whose state changed. |
| GET | `/suites/{id}/suggestions` · POST `/suggestions/{id}/accept` · `/suggestions/{id}/reject` | Automatic-coverage review queue: proposed rules; accepting one creates the check. |
| GET | `/suites/{id}/cadence` | The bound pipeline's cadence — a freshness-threshold hint. |
| GET | `/suites/{id}/deletion_impact` | Exact dependent counts a suite delete would destroy. |
| GET / PUT | `/suites/{id}/column-policy` | Read / set the failing-sample redaction policy. |
| POST | `/suites/{id}/column-policy/suggest` | Heuristic PII-column suggestions from a profile. |
| POST | `/suites/{id}/profile` | Column profiler (no persistence; audited as a data access). |
| GET | `/suites/{id}/columns` | Column names/types of the resolved target (cheap authoring aid). |
| GET | `/suites/{id}/batch-preview` | Which files a flat-file batch pattern currently matches. |
| GET / POST | `/suites/{id}/shares` | List / grant per-suite access (`view` / `edit`). |
| PATCH / DELETE | `/suites/{id}/shares/{user_id}` | Change / revoke a grant (Viewers cap at `view`). |
| GET / PUT / DELETE | `/suites/{id}/notifications` | Per-suite alert config (channels, `alert_on`, auto-resolve). |

### Running & results

| Method | Path | What |
|---|---|---|
| POST | `/suites/{id}/run` | Trigger a run (returns a run id to poll). |
| GET | `/runs` · `/runs/{id}` | List runs / get a run with its results (reads are access-audited — ADR 0041). The list filters on `suite_id`, `status`, `trigger` (the kind that started the run: `manual`, `schedule`, `mcp`, `probe`, `suite`, or a provider such as `adf`), `created_from` (inclusive) and `created_until` (exclusive), and `exclude_run_id` leaves one run out of the page and the total. |
| GET | `/runs/{id}/progress` | Live per-check progress. |
| POST | `/runs/{id}/cancel` | Cancel a queued/running run. |
| GET | `/runs/{id}/results/{rid}/comparison_report` | CSV/XLSX diff report of a comparison result (derived on demand, never stored). |
| GET | `/dashboard/summary` | KPIs + run trend + per-suite performance. |
| GET | `/dashboard/dimensions` | Each DQ dimension across every suite (workspace-wide, identical for every member). |
| GET | `/dashboard/coverage` | Coverage of the asset inventory and the false-positive rate of automatic checks. |
| GET | `/dashboard/onboarding` | Which first-run steps the workspace has done. |

### Assets & incidents

| Method | Path | What |
|---|---|---|
| GET | `/assets` · `/assets/{id}` | The monitored tables/files (ADR 0034/0037): health rollup, composing suites (grant-filtered), lineage. Paged, `X-Total-Count`. The detail carries the effective `owners` and their `owner_source`: `asset` (set explicitly), `suite` (the owners of the suites on it) or `none`. Suite owners are named only through suites you can view, and `restricted_owner_suite_count` counts the rest. |
| PATCH | `/assets/{id}` | Set owner / description (workspace-Admin-only). |
| GET | `/assets/{id}/column-lineage` | Trace one column's lineage upstream or downstream. |
| GET | `/incidents` · `/incidents/{id}` | Open/acknowledged/resolved incidents with the evidence card (suite-granted; 404-no-leak). Each carries `assignee` (null when nobody is assigned) and `assignee_has_access`; the list filters by `assignee=me\|none\|<user id>`. |
| POST | `/incidents/{id}/ack` · `/incidents/{id}/resolve` | Lifecycle transitions (requires `edit` on the suite). |
| GET | `/incidents/{id}/assignable` | Who the incident can be assigned to: everyone with `edit` or better on its suite (its owner, `edit` grantees, workspace admins; never a workspace Viewer), sorted by name. Needs `edit` on the suite. |
| PATCH | `/incidents/{id}/assignee` | Assign (`{"user_id": …}`) or unassign (`{"user_id": null}`). The caller and the assignee both need `edit` on the suite; a resolved incident's assignee is fixed (409). |
| GET | `/incidents/{id}/narrative` | The latest root-cause narrative for an incident (`view`). |

### Scheduling & orchestration

| Method | Path | What |
|---|---|---|
| GET / POST | `/schedules` | List / create cron schedules. |
| GET / PATCH / DELETE | `/schedules/{id}` | Read / update / delete. |
| GET / POST | `/trigger-bindings` | List / create pipeline→suite trigger bindings. |
| GET / PATCH / DELETE | `/trigger-bindings/{id}` | Read / update (incl. enable/disable) / delete. |
| GET | `/pipeline_runs` · `/orchestration/pipelines` | Monitored orchestrator runs. |
| GET | `/orchestration/near-misses` | Succeeded pipeline runs that matched **no** enabled binding (why a trigger never fired). |
| POST | `/orchestration/gate` | Pipeline gate (ADR 0046): start the bound suites for this pipeline run and report the verdict, or only read it. Idempotent per `provider_run_id`; poll until `state` is `passed` / `failed` / `error`. |
| POST | `/orchestration/events/{provider}` | Inbound webhook (adf / airflow / dbt) — authenticated by shared-secret / HMAC, not a PAT. |

### LLM-assisted authoring (ADR 0042)

Each POST queues an async invocation (`202`, `LlmInvocationQueued`) run by the worker
against the configured `LLMProvider`; poll `GET /llm/invocations/{id}` for the result.
Rate-limited under a dedicated `llm` class (per-principal and per-IP), since each call is
an outbound model request.

| Method | Path | What |
|---|---|---|
| POST | `/llm/sql_generation` | Draft a custom-SQL check from a natural-language rule (suite edit). |
| POST | `/llm/check_suggestions` | Suggest checks for a suite from its column profile (suite edit). |
| POST | `/llm/rca_narrative` | Root-cause narrative for a failed check, from an incident's evidence card. |
| GET | `/llm/invocations/{id}` | Poll one invocation — requester or workspace admin only. |

### Admin (workspace-admin only)

| Method | Path | What |
|---|---|---|
| GET | `/admin/suites` · `/admin/users` · `/admin/access` | Unscoped workspace-wide views. |
| GET | `/admin/overview` | The four Overview stat cards — members, suites, open incidents, runs today (UTC day). |
| PATCH | `/admin/users/{id}/role` | Change a workspace role (last-admin guarded; demoting yourself needs `confirm_self`; audit-tabled). |
| DELETE | `/admin/suites/{id}/access/{grant_id}` | Revoke any per-suite share, on any suite (audited as an admin override). |
| POST | `/admin/suites/{id}/transfer` | Transfer suite ownership. A viewer cannot own (422); transferring to the current owner is a 409. The previous owner keeps an `edit` grant unless `keep_previous_owner_access` is false. |
| DELETE | `/admin/suites/{id}` | Delete any suite. Same cascade as the owner's own delete; the audit event carries the destroyed counts. |
| GET | `/admin/members` | Workspace membership, with whether enforcement is on and how many users a first add would import. |
| POST | `/admin/members` | Admit an address, with an optional initial role. The first add turns enforcement on and imports existing users for review (audited). |
| DELETE | `/admin/members/{id}` | Withdraw a membership — bites on the next request for every credential kind. Last-admin guarded; `confirm_self=true` to remove your own (audited). |
| POST | `/admin/members/{id}/confirm` | Clear the provisional flag on an imported member. Grants nothing new (audited). |
| GET | `/admin/offboarding/{user_id}/preview` | What offboarding this user would do: suites they own with counts, live tokens and sessions, whether membership can be withdrawn here, and whether they are the last admin. Reserves nothing. |
| POST | `/admin/offboarding/{user_id}` | Transfer every suite they own, reassign their active incidents on those suites to the heir and unassign the rest (`incidents_reassigned`, `incidents_unassigned`), revoke every token and session, withdraw their membership — one transaction. Last-admin guarded; `confirm_email` must match. A step that cannot run is reported in `skipped` with its reason. Authored history is kept (audited). |
| GET | `/admin/audit-events` | The append-only audit log (config + data-access events, ADR 0041). |
| POST | `/admin/audit-events/{event_id}/scrub` | Scrub a check event's `config` to its tested `column` (the one audited exception to append-only), with a required `reason`. 409 when nothing is left to scrub or the event no longer matches its hash. |
| GET | `/admin/audit-events/verify` | Verify the audit log's hash chain for tampering. `broken` with a null `first_break` means every link holds but `unreached_count` hashed events are not in the chain, or `late_unhashed_count` events with no hash are dated more than a day after the chain started. With an `object_lock` anchor, `anchors` reads the published heads back and reports each as present / purged / missing / malformed (`unavailable` when the store cannot be read), and matches scrub receipts against scrub events (`unanchored_scrub_count`). `scrubbed_count` counts rows vouched for by a scrub record. |
| POST | `/admin/data-subject-requests/export` · `…/erase` | Export or erase every captured sample cell naming `column` = `value` (GDPR/CCPA subject requests; erase is audited). |
| GET | `/admin/health` | Workspace health — poll staleness, beat heartbeat, queue depth, and per-connection credential health. |
| GET / PUT | `/admin/llm` · POST `/admin/llm/test` | Outbound-LLM provider config; the test probes a draft without saving it. |
| POST | `/admin/auth-email/test` | Send a test email to the caller over the configured `AUTH_EMAIL_*` transport (throttled per admin). |
| GET | `/admin/deployment` | Declared residency / deployment posture (`DEPLOYMENT_REGION`); `zero_sample_mode` is the effective value and `zero_sample_source` says which of env / setting turned it on; `external_transfers` enumerates every way data can leave, on or off, including OpenLineage emission and the tamper anchor. |
| GET | `/admin/privacy` | Zero-sample mode: effective value, stored toggle, source, whether the environment pins it. |
| PUT | `/admin/privacy` | Set zero-sample mode (audited); 409 when the environment pins it on and the request turns it off. |
| GET | `/admin/scoring` | Health-score penalty weights in force, whether they are the defaults, and the defaults themselves. |
| PUT | `/admin/scoring` | Set the weights (audited); 422 unless `0 ≤ warn ≤ fail ≤ critical` and `critical > 0`. |
| DELETE | `/admin/scoring` | Reset the weights to the defaults (audited). |
| GET | `/admin/orchestration/webhooks` | Webhook receiver URLs + auth mode per provider. |
| POST | `/admin/orchestration/webhooks/{provider}/regenerate` | Mint a new webhook secret / signing key; the value is returned once, the previous one is accepted until `grace_until` (audited). |
| POST | `/admin/orchestration/poll-now` | Queue an immediate orchestration poll for every connection, or one with `?connection_id=`. |
| GET | `/admin/inventory-sync` | Per-connection inventory-sync state; counts are `null` until a sync has run. |
| PATCH | `/admin/inventory-sync/{connection_id}` | Turn inventory sync on or off (through the connection-update path: versioned, audited). |
| POST | `/admin/inventory-sync/{connection_id}/run` | Queue one inventory sync now. |
| GET | `/admin/secret-sweep` | Last orphan-secret sweep report — `never_run` if the sweep hasn't recorded one. |
| POST | `/admin/secret-sweep/run` | Run the orphan-secret sweep now, always report-only (audited). |
