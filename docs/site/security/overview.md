# Security & data handling

How DataQ authenticates users, stores secrets, handles the data it sees, and what it keeps.
This page is for people evaluating or operating DataQ. It is **not** a legal compliance
certification: much of GDPR or HIPAA is organizational (DPAs, BAAs, consent, lawful basis)
and belongs to the deploying organization.

## At a glance

DataQ is customer-deployed. It holds check definitions, run results, and the credentials it
uses to reach your datasources. It does not copy your tables. The data it does keep that can
be personal is small and bounded: failing-row samples, a few observed values, and email
addresses of its own users.

The design assumes:

- **The public internet is hostile.** Only the frontend is reachable. Every API request is
  authenticated by the API itself, even behind the proxy.
- **Users are not all equal.** A caller sees only the suites they own or are shared on. A
  workspace role decides who may change connections and settings.
- **Values from your warehouse are untrusted input.** They are redacted before they are
  stored, rendered under a strict Content-Security-Policy, and never written to logs.
- **The database operator is not fully trusted.** The audit log is hash-chained and can be
  anchored outside the database, so an edit made outside the app can be detected.

## Authentication & access

### Sign-in modes

A deployment runs one or more of these. The backend infers the mode from its settings; the
frontend's `DATAQ_AUTH_MODE` is set separately and must match (see
[`.env.app.example`](https://github.com/TheurgicDuke771/DataQ/blob/main/.env.app.example)).
The backend refuses to start on a half-configured email block.

| Mode | Credential | Notes |
|---|---|---|
| **OIDC single sign-on** | Bearer JWT from your identity provider | Any standards-compliant issuer (validated against Azure AD and AWS Cognito). The API validates the token on every request. DataQ stores no passwords |
| **Email one-time code** | `dq_sess_` session cookie | For deployments with no identity provider. Opt-in. See [Email as the root of trust](#email-as-the-root-of-trust) |

SSO and email codes can run together. Personal access tokens work in every mode.

**Who may hold an account is your decision, not your identity provider's.** DataQ creates a
user on first successful sign-in, so without a gate the provider's *registration* policy
becomes DataQ's *access* policy. Use one or more of these:

- Keep the identity provider invite-only. The AWS reference stack sets
  `allow_admin_create_user_only` on its Cognito pool; an Azure AD tenant is invite-only by
  nature.
- For a generic OIDC issuer, set `OIDC_ALLOWED_EMAILS` / `OIDC_ALLOWED_DOMAINS`. The list is
  checked on **every request**, so removing an entry also locks out an existing account.
  When both are empty, anyone the issuer vouches for is admitted, and the API logs
  `auth_oidc_no_signup_allowlist` at WARNING on every boot. The Azure AD path has no
  app-side allowlist: tenant membership is the gate.
- For email codes, `AUTH_OTP_ALLOWED_EMAILS` / `AUTH_OTP_ALLOWED_DOMAINS` is required. There
  is no open registration.
- Use the workspace member list (below).

### Personal access tokens

Users mint `dq_live_` tokens for scripts and AI clients ([API keys](../guides/api-keys.md)).

- The plaintext is shown once. Only a SHA-256 hash is stored.
- Every token expires: 90 days by default, at most 365. There are no non-expiring tokens.
- A token carries exactly its owner's access, on REST and MCP. A role change applies to
  existing tokens on their next request.
- Tokens can be revoked at any time.

### Email one-time codes

- DataQ mails a 6-digit code. A code expires in 10 minutes, is single-use, allows 5
  attempts, and is replaced by a new request.
- Requests are capped per mailbox and per IP.
- A verified code sets an **HttpOnly, SameSite=Lax** session cookie. The session has a
  fixed lifetime (`AUTH_SESSION_TTL_HOURS`, default 24) and no refresh token. Expiry and
  revocation are checked on every request, and logout revokes the session on the server.
  Sessions are stored as SHA-256 hashes.
- MCP never accepts a session. It is a browser credential; PATs are the headless one.

**The cookie's `Secure` flag.** By default the backend marks the cookie `Secure` only when
the proxy's `X-Forwarded-Proto` says `https`. The reference nginx forwards the edge's header
and uses its own scheme only on a direct connection, so this is correct on the shipped
stacks. Behind your own proxy, either confirm it forwards the client-facing scheme or set
`AUTH_SESSION_COOKIE_SECURE=true`, which stops consulting the header. Leave it unset only
for plain-HTTP local use: there, a forced `Secure` cookie is silently never sent back.

**Mail transport.** `AUTH_EMAIL_TLS_MODE` is `starttls` (default), `implicit` (port 465) or
`none` (test only; every send logs a warning). `AUTH_EMAIL_CA_BUNDLE` trusts a private CA
for the mail relay only; it does not change the trust store any other client uses. There is
no option to skip certificate verification.

**Test the relay before turning codes on.** `POST /api/v1/admin/auth-email/test` (admin
only) sends a real message to the calling admin's own address and reports which stage
failed: `connect`, `tls`, `auth` or `send`. It takes no recipient argument. The SMTP
password is never returned or logged; the recipient address appears only in the response.
Calls are capped per admin (`ADMIN_EMAIL_PREFLIGHT_PER_10MIN`, default 3 per 10 minutes;
`0` disables the cap) so a scripted admin token cannot get your relay account blocked. Over
the cap is a `429`; the cap fails open if its counter store is down.

### Email as the root of trust

Under email codes, **the mailbox is the credential**.

- **Mailbox compromise is account compromise.** There is no second factor. For an admin, it
  is workspace compromise, including every suite's failing-row samples.
- **One user per normalized email.** An emailed code for an address that already signed in
  through SSO signs in as that same user, so grants and tokens never split across sign-in
  methods. In a deployment running both, a code is a second way into an SSO identity. If
  your identity provider enforces MFA and your mail does not, the code is the weaker door;
  consider limiting the allowlist to addresses with no SSO identity.
- **No account enumeration from the response.** The request and verify endpoints answer
  with the same status and body whether or not an address is known. The request endpoint
  holds every answer to a minimum time (`AUTH_OTP_REQUEST_MIN_SECONDS`, default 1 s), and
  the mail is sent by the worker, not on the request path, so relay latency cannot reach
  the response. A failed send is logged (`otp_send_task_failed` on the worker,
  `otp_request_dispatch_failed` on the API) while the response stays `ok`. A rejected code
  is held to its own minimum (`AUTH_OTP_VERIFY_MIN_SECONDS`, default 0.5 s), because an
  address with a live code does more database work than one without. A successful
  verification is not held.
- **Limits of the timing floors.** A database round trip or broker publish slower than the
  floor still shows, and `0` removes a floor. They raise an attacker's cost; they are not a
  constant-time guarantee.
- **Your part:** MFA on the mailboxes, SPF/DKIM/DMARC on the mail domain, and a short
  allowlist. If you have an identity provider, prefer SSO.

### Workspace members and roles

Authorization has two axes: a workspace role, and a per-suite grant.

- **Per-suite grants.** A suite is shared with a person as **view** or **edit**. A caller
  only ever sees suites they own or are shared on. Only Admins see everything.
- **Workspace members.** An Admin admits and removes addresses in **Admin → Members**. While
  the list is empty, the allowlist settings alone decide who may sign in. Once it has
  entries, a person is admitted if the list **or** an allowlist names them. Removing a
  member takes effect on their next request, for every credential they hold: SSO, browser
  session and every PAT. Membership does not create accounts at your identity provider.
- **Roles** are stored per user (`admin`, `member`, `viewer`):

| Role | Can |
|---|---|
| **Admin** | See every suite, its results and failing-row samples. Revoke any share, transfer or delete any suite (audited, with the counts deleted). The only role that can create, edit, delete or re-credential a **connection**, test an unsaved connection draft, or change workspace settings |
| **Member** | Create suites; reference, test and run against existing connections. Cannot change a connection |
| **Viewer** | Read only, everywhere. Capped at `view` on any share, and cannot test a connection (a test opens an outbound connection with stored credentials). The cap applies at use, so demoting someone downgrades their existing `edit` shares at once |

Because Admin visibility includes failing-row samples, grant it sparingly.

- **Offboarding.** One admin action transfers a departing user's suites, hands their open
  incidents to the new owner or unassigns them, revokes their PATs and sessions, and removes
  their membership, in one audited transaction. Their history and
  user row stay; erasure is the separate data-subject-rights request.
- **Break-glass admins.** `WORKSPACE_ADMIN_EMAILS` grants Admin to the listed addresses, for
  a new or locked-out workspace. It only grants: removing an address never demotes anyone.
  This means **anyone who can set the API container's environment can make themselves an
  Admin**, with no role change, audit row or approval. Treat write access to that
  environment as Admin access in access reviews, and leave the list empty in steady state.
- **The last Admin cannot be removed.** A role change must leave at least one Admin with a
  stored role; allowlist Admins do not count, because the entry can vanish on the next
  deploy. Every role change writes an audit row (`user.role_change`) in the same
  transaction as the change.

## Network exposure

- **The frontend is the only public surface.** The API runs on internal ingress. The
  frontend serves the SPA and proxies `/api`, `/mcp` and `/healthz` to the API on the same
  origin. Inbound orchestration webhooks arrive the same way.
- **Endpoints without a user credential.** The three orchestration webhooks (each with its
  own secret, see [Secrets](#secrets)), the email sign-in and logout endpoints, and the
  `/healthz` and `/readyz` probes. `/readyz` never returns error text.
- **The MCP endpoint is fail-closed.** It is not mounted unless a sign-in mode is
  configured. It reads the `Authorization` header only and never a cookie, so a signed-in
  browser lured to a hostile page cannot drive it. It accepts a PAT, or under SSO the same
  OIDC bearer the API accepts. With email codes only, a PAT is the only credential: a
  session token is rejected by prefix, and any other bearer is rejected outright.
- **Browser security headers.** Every frontend response carries a Content-Security-Policy
  (`default-src 'self'`, `script-src 'self'`, `object-src 'none'`, `frame-ancestors 'none'`,
  `base-uri 'self'`, `form-action 'self'`), HSTS (`DATAQ_HSTS`, default one year with
  subdomains), `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, a
  `Referrer-Policy` and a `Permissions-Policy`. The CSP matters here because the UI renders
  values from your warehouse. `connect-src` is set per deployment (`DATAQ_CSP_CONNECT_SRC`)
  because the browser talks to your identity provider directly. The image default is
  `https:` so an upgrade cannot break sign-in; the reference stacks narrow it to their
  provider's origins.
- **CSRF.** The session cookie is `SameSite=Lax`, which blocks cross-site POSTs. That holds
  only while no GET changes state, so a test audits the whole route table for one. Sign-in
  and sign-out are POST-only.
- **Rate limiting.** The API applies a 60-second fixed-window limit on every surface: per
  token for authenticated calls (default 300/min), per client IP for anonymous calls
  (120/min), and separate buckets for sign-in (10/min per IP), webhooks and LLM calls, plus
  a per-IP ceiling across rotated tokens. `RATE_LIMIT_ENABLED` turns it off. The limiter uses Redis and fails open if Redis is
  down. On AWS, a WAF per-IP rule on CloudFront sheds floods before they reach the app.
- **Origin secret.** When `DATAQ_ORIGIN_SECRET` is set, nginx rejects any request without
  the matching header. The AWS stack sets it so only CloudFront can reach the load balancer.
- **Interactive API docs** (`/docs`, `/redoc`, `/openapi.json`) are off when
  `ENVIRONMENT=prod`.
- **Kubernetes.** The Helm chart exposes only the frontend through its ingress. It ships
  NetworkPolicies (API accepts traffic from the frontend only; worker and beat accept none),
  off by default (`networkPolicy.enabled`).

## Secrets

- **Datasource credentials, webhook keys and channel secrets live in a secret store**, never
  in the database or in git: Azure Key Vault, AWS Secrets Manager, or OpenBao. The app
  reaches the store with a managed identity (Azure) or task role (AWS). A local-only `env`
  backend exists for development.
- **Rows store a reference (a name), not the value.** Version history never records a
  credential, so a credential rotation creates no version. Deleting a connection deletes its
  secret (Key Vault keeps it soft-deleted for its retention window).
- **References are server-owned.** A client may echo back the reference already stored on a
  connection, but cannot introduce or change one. Otherwise a caller could name someone
  else's secret and have the server use it.
- **A stored credential is never sent to a destination the caller changed.** Each
  connection type declares the fields that decide where its credential goes (for example
  host and port, a Snowflake account, an endpoint URL, a catalog URI, TLS and auth
  settings). Changing one requires re-supplying the credential in the same request;
  otherwise the update is rejected with `422 credential_redirect`. Notification channels
  follow the same rule. This is why an Admin, who may rotate a credential, still cannot read
  one.
- **Inbound webhooks are authenticated.** ADF by a shared-secret token in the URL (compared
  in constant time; request logs record the path only, never the query string). Airflow and
  dbt by an HMAC-SHA256 signature over the raw body.
- **Orphan-secret sweep.** A daily task compares the store with every row that should own a
  secret and reports entries nothing references (after a 30-day grace period). It only
  reports unless `SECRET_ORPHAN_PURGE=true`. The last result is visible to Admins at
  `GET /api/v1/admin/secret-sweep`, with names only. A store outage is reported as an error,
  not as "no orphans". An on-demand run (`POST /api/v1/admin/secret-sweep/run`) is always report-only.

## The data DataQ sees, stores, and redacts

DataQ runs checks *against* your data. It is not a copy of it. It stores:

- **Metadata:** suites, checks, connection settings (no secrets), schedules, trigger
  bindings, assets and lineage.
- **Results:** pass/fail per check, a numeric `metric_value`, and for a failing check a
  sample of at most 20 failing rows.

**Failing-row samples are the one place results can carry personal data.** They are
redacted before they are stored, column by column (see
[Column classification](#column-classification-from-your-warehouse)). Masked values become
`<redacted>`; counts and the row and column shape are kept.

**A metric can be a cell.** An `aggregate` check measuring min or max records one value of
its column. On a column marked sensitive, that value is withheld on every read path (REST,
MCP, the trend view, incident evidence, alerts and webhooks): it is sent as null with a
`metric_value_redaction` reason.

**Zero-sample mode** stores no failing-row sample at all, only aggregates. It applies at the
single write path every check kind uses, so results, alerts and MCP all inherit it. Turn it
on with `PRIVACY_ZERO_SAMPLE_MODE=true`, or as an Admin under **Admin → Settings → Privacy &
failing samples** (applies from the next run, no restart). The effective setting is the
environment value **or** the stored toggle, so a deployment that sets the variable cannot be
turned off from the app. `GET /api/v1/admin/deployment` reports the effective value and its
source. Turning it on does not delete samples already stored; the retention sweep does.

**Logs and traces** are redacted at the logger, and secret values never enter them.

**Version history.** Every connection and check edit is snapshotted (name and settings,
never a credential) and shown in the History drawer. A value pasted into a settings field by
mistake would otherwise stay readable there, so an old version can be **redacted**: its
stored settings are emptied (a check version keeps the column it tested), and the row
records who did it and when.

- Connection versions: a workspace Admin, one version or all but the current one.
- Check versions: the suite owner or an Admin. An `edit` share can restore a version but not
  redact one. A redacted check version cannot be restored.
- The current version cannot be redacted; edit the entity first.
- Each redaction is audited by version number, never by value. Connection audit events never
  hold settings. Check audit events do, so redacting a check version also scrubs the
  matching check events (see [Audit log](#audit-log-and-tamper-evidence)).

## Retention

Daily sweeps delete or scrub data past these windows:

| Data | Default | Setting |
|---|---|---|
| Failing-row samples and list-shaped observed values | 30 days; the row and `metric_value` stay for trends | `SAMPLE_FAILURES_RETENTION_DAYS` |
| Audit events | 365 days (each purge is checkpointed in the chain) | `AUDIT_RETENTION_DAYS` |
| Email sign-in codes | 24 hours | `OTP_CODES_RETENTION_HOURS` |
| Sign-in sessions, after they expire or are revoked | 7 days | `AUTH_SESSIONS_RETENTION_DAYS` |
| In-app notifications | 90 days | `NOTIFICATIONS_RETENTION_DAYS` |
| What an LLM returned, and the free text of a SQL-generation request | 90 days; a narrative waits while its incident is open or acknowledged | `LLM_CONTENT_RETENTION_DAYS` |
| LLM invocation records (requester, kind, suite, token counts) | Same as audit events | `AUDIT_RETENTION_DAYS` |
| Assets no longer seen | 30 days | `ASSET_ORPHAN_RETENTION_DAYS` |

Not swept: incident evidence snapshots (a data-subject erasure does reach them).
Deleting a suite deletes its checks, runs, results and incidents.

## Encryption

**In transit.**

- HTTPS on every public surface, and TLS to PostgreSQL (`sslmode=require`) in both reference
  cloud stacks.
- Plaintext hops inside the reference cloud stacks, stated plainly:
  - **Azure:** frontend → API and app → Redis (password-protected) inside the Container Apps
    environment.
  - **AWS:** CloudFront → load balancer (HTTP only; the origin secret blocks other callers)
    and frontend → API inside the VPC. The first crosses the AWS network. Redis uses TLS
    (`rediss://`).
- The frontend can hold its own certificate (`DATAQ_TLS_CERT` / `DATAQ_TLS_KEY`) and verify
  the API's (`DATAQ_API_UPSTREAM_CA`). The prebuilt local stack (`docker-compose.ghcr.yml`)
  uses TLS on every hop, including PostgreSQL and Redis.

**To your datasources.** Each connection type uses its own transport; see
[Datasources & checks](../guides/datasources-checks.md).

- **SQL Server** (SQL Server, Azure SQL, Synapse, Fabric) is always encrypted and always
  verifies the certificate and hostname; nothing turns either off. DataQ replaces the
  driver's hostname check with its own: DNS subject-alternative names, a wildcard only as a
  whole left-most label, an IP only against an IP entry, never the certificate's CN.
- **PostgreSQL, MySQL and Redshift** default to `sslmode=require`. On Redshift every mode,
  `require` included, verifies the chain against Amazon's CAs.

**Writes to your datasources.** DataQ only reads, and the guard differs per engine:

- PostgreSQL, MySQL and Redshift sessions are read-only at the server.
- Snowflake, Unity Catalog, Trino, SQL Server, Athena and BigQuery have no such session
  setting. There the guard is the custom-SQL validator (one read-only `SELECT`/`WITH`
  statement) plus the account's own grants: a read-only role, a `db_datareader` login on SQL
  Server, a read-only IAM policy on Athena, `roles/bigquery.dataViewer` and
  `roles/bigquery.jobUser` on BigQuery.
- A DQX check submits a job to your own Databricks workspace.

**At rest.** PostgreSQL, the secret stores and the telemetry backends are encrypted at rest
in both reference stacks. The AWS Redis (the Celery broker and rate-limit counters, not a
data store) is not.

### At-rest encryption per resource

**Azure reference stack**

| Resource | Encrypted at rest | Key | Source |
|---|---|---|---|
| PostgreSQL Flexible Server, including logs, WAL and backups | Always | Service-managed | [Data encryption at rest](https://learn.microsoft.com/azure/postgresql/security/security-data-encryption) |
| Key Vault (connection and channel secrets) | Yes | Microsoft-managed | [About keys](https://learn.microsoft.com/azure/key-vault/keys/about-keys#compliance) |
| Log Analytics and Application Insights | Yes | Microsoft-managed | [Azure Monitor data security](https://learn.microsoft.com/azure/azure-monitor/logs/data-security) |

**AWS reference stack**

| Resource | Encrypted at rest | Key | Notes |
|---|---|---|---|
| RDS PostgreSQL | Yes | AWS-managed KMS | `storage_encrypted = true` in the stack |
| Secrets Manager | Yes | AWS-managed KMS | |
| ElastiCache Redis | **No** | | Broker and counters only, but flagged here because it sits beside an encrypted database |

### Customer-managed keys (CMK)

Both stacks use service-managed keys. Customer-managed keys are not wired into the reference
IaC, because they are a deployment topology rather than a switch:

- **On Azure PostgreSQL, CMK is chosen at server creation and cannot be changed.** Moving an
  existing server to CMK means restoring a backup onto a new server
  ([limitations](https://learn.microsoft.com/azure/postgresql/security/security-data-encryption#limitations-of-customer-managed-keys-cmk)).
- **The IaC must own the server from creation.** A stack that attaches to an existing
  server has nothing to attach a key to.
- **The key vault must be undeletable.** If the vault holding the key is deleted, the server
  refuses every connection. That needs purge protection (irreversible; the Azure stack's
  `key_vault_purge_protection` defaults to `false`) and 90-day deleted-vault retention,
  which is fixed when the vault is created.
- **Key rotation is an operational commitment.** An expired, disabled or unreachable key
  takes the database offline within about an hour.

## Column classification from your warehouse

DataQ masks failing-row samples by default and shows only what it can justify. The strongest
justification is your own governance: a column classified in the warehouse sets a floor that
a suite setting cannot lift.

### The convention

Tag **columns** with the key **`dataq_classification`** (case-insensitive). This is fixed,
not a per-connection mapping: a mapping would be a second, unreviewed security control, and
a typo in it could un-mask a column.

| Value | Effect |
|---|---|
| `sensitive` · `pii` · `confidential` · `restricted` · `secret` | **Always masked.** A suite policy cannot show it |
| `public` · `non_sensitive` · `nonsensitive` | Cleared: may be shown unless the values themselves look like personal data |
| anything else | **Ignored**, as if untagged |

- **Snowflake's own `PRIVACY_CATEGORY`** is also read. Its values (`IDENTIFIER`,
  `QUASI_IDENTIFIER`, `SENSITIVE`) all mask. It never clears: Snowflake omits the tag rather
  than marking data public.
- **Unknown values are ignored, not guessed.** `internal` is the example: it is often the
  default stamp on everything, and reading it as a clearance would un-mask whole tables.
- **Only tags on the column itself count.** A tag on a table or schema is reported against
  every column beneath it; reading it as a per-column clearance would clear a schema from
  one misplaced `public`.
- **The tag name is matched without its namespace.** A tag *named* `dataq_classification`
  is honoured wherever it lives. Do not create tags with this name for anything else.

**Masking flows downstream through column lineage.** When recorded column-level lineage
shows a column is copied or derived from a column tagged sensitive, the downstream column is
masked too.

- Only `sensitive` travels. Nothing inherits a `public` clearance.
- A column's own tag wins. A downstream column tagged `public` (for example because it is
  hashed) is shown, but a further copy of the sensitive origin is still masked.
- Only recorded column pairs count, and only for upstream tables whose tags DataQ has read.
- It applies on every read path, including stored incident evidence and alert cards, which
  are re-masked when read.
- A lineage walk that hits its size cap logs `column_tags_propagation_truncated`.
- `LINEAGE_CLASSIFICATION_PROPAGATION=false` turns it off.

To see why an untagged column is masked, open the asset: **Masked through lineage** lists
each inherited column and its source. The same list is `inherited_classifications` on
`GET /api/v1/assets/{id}` and the MCP `get_asset` tool.

### Why a sample column was masked

Every surface that lists masked columns (`redacted_columns` on `GET /api/v1/runs/{id}`, the
MCP `get_run_results` and `get_suite_results` tools, and every alert channel) also gives the
reason per column in `redaction_reasons`. The run page shows it beside each column. The
reasons, in the order they are consulted:

| Reason | What decided | What lifts it |
|---|---|---|
| `own_tag` | The column's own warehouse classification | Re-tag the column |
| `inherited_tag` | `sensitive` inherited through column lineage | Tag the downstream column `public` |
| `policy` | The suite's `pii_columns` | Edit the suite's column policy |
| `unclassified` | Fail-closed mode, and nothing cleared the column | A `public` tag, or the suite's `identifier_column` |
| `detected` | The profiler found personal-data-shaped values | A warehouse tag, or name it as `identifier_column` if it is a false positive |
| `classifier` | The name or values are personal data (for example an `EMAIL` column) | Nothing |
| `default_mask` | Nobody classified the column, so it is masked as a precaution | Name it as `identifier_column`. Outside fail-closed mode a `public` tag does not lift it |

`default_mask` does **not** mean the column holds personal data, only that DataQ cannot say
it does not. Only the first reason is reported, so lifting it can reveal the next one.

### Personal data the profiler detects

Many datasources have no warehouse tags, and on any datasource a column can start carrying
personal data after it was classified. The profiler reads each column's most frequent values
(a row sample on files and Iceberg) and runs two detectors on the **values**: email addresses
and encoded blobs. A detection is saved on the asset and masks that column on every read path.

Detections are additive only, and rank below every decision a person made:

| Authority | Against a detection |
|---|---|
| The column's own warehouse tag, either way | Wins |
| `sensitive` inherited through lineage | Wins |
| The suite's `pii_columns` | Masks regardless |
| The suite's `identifier_column` | **Clears it** (the only exit for a false positive where there are no tags) |
| Fail-closed mode | A detection never clears; an undetected column is not cleared either |
| The value classifier on the sample | Ranks below: a saved detection holds even if a later sample looks clean |

- A detection does not flow through lineage.
- A later profile that no longer sees the values changes nothing. Only a **workspace Admin
  dismissing it** on the asset page (**Detected personal data**) stops it masking. Dismissal
  is audited and survives a re-detection; the panel keeps showing "last seen". There is no
  MCP tool for dismissal.
- A suite with a **PII drift** check profiles its table on every run. Such a run publishes
  all its results together at the end, so no sample can be read before the detection that
  masks it is saved.
- The asset detail (`GET /api/v1/assets/{id}`, MCP `get_asset`) lists every detection with
  its effect (`masks`, `overridden_by_tag` or `dismissed`) and the time of the last full
  profile. No timestamp means no full profile has run. An unlisted column is not thereby
  clean: only the values a profile saw were examined, and only for those two shapes.

### Fail-closed mode

Set `require_classification` on a suite's column policy when "unclassified" should mean "do
not show". Then no column is shown unless a `public`-family tag or the suite's
`identifier_column` clears it, and the name heuristic is not consulted (a column called
`field_7` can hold national ID numbers). It is off by default, because a fully masked
failing row is hard to act on.

### How much of a failing column the value classifier sees

When nothing above decides a column, the value classifier decides from the failing values:
mostly email addresses or encoded blobs mask it. The stored sample is 20 rows, so on a large
failure the classifier also gets counts over up to the first **5,000** failing rows. That
keeps a column masked when its first 20 values look harmless and the rest do not.

| Lane | Where the 5,000 rows come from |
|---|---|
| Flat files (ADLS, S3, GCS), Iceberg, Unity Catalog frame batch | The table already in memory. No extra query |
| Snowflake, the SQL engines, Unity Catalog SQL pushdown | One extra query per failing check: the check's own failing condition, selecting only the tested and identifier columns, `LIMIT 5000` |

The extra query runs only when the check found more than 20 unexpected rows, tests a single
column, and the result could change whether a column is masked. It never runs in zero-sample
mode. If it fails, the check result is unaffected, the column is classified from the 20
stored values, and the worker logs `gx_value_signal_sample_failed` at WARNING.

### Who can apply the tags, and what DataQ needs to read them

**Applying** a tag on Snowflake needs either `APPLY TAG` on the account, or `APPLY` on the
tag together with `OWNERSHIP` of the object. `CREATE TAG` alone is not enough. A
role-scoped Snowflake programmatic access token cannot switch roles, so a token issued for a
read-only role stays read-only.

**Reading** needs nothing extra. DataQ queries
`INFORMATION_SCHEMA.TAG_REFERENCES_ALL_COLUMNS` (Snowflake) and
`information_schema.column_tags` (Unity Catalog) as the connection's own role, not
`ACCOUNT_USAGE`, which lags by up to two hours. `PRIVACY_CATEGORY` is visible to the
connection role without `IMPORTED PRIVILEGES` on the `SNOWFLAKE` database. A role that
cannot see a tag gets no rows rather than an error, so if you restrict tag visibility,
confirm the connection role can still read both tags.

### Where it applies

Only **Snowflake** and **Unity Catalog** have a column-tag source DataQ reads. Every other
datasource relies on the suite policy, the profiler detections, the classifier and
fail-closed mode. SQL Server and Azure SQL do have sensitivity classifications
(`sys.sensitivity_classifications`), but DataQ does not read them yet: a login without
permission to see them gets an empty result, which would look like "nothing is sensitive".

### How fresh it is

Tags are re-read when a suite runs against the table, at most every 15 minutes, and cached
on the asset. A new classification applies from that read on, including to samples stored
before it. If tags cannot be read (no permission, warehouse down), DataQ logs it and keeps
the last tags it read. A failed read is never treated as a clearance.

## Data residency

GDPR Chapter V asks where data lives and what can move it elsewhere. This section describes
how DataQ answers both. `GET /api/v1/admin/deployment` (workspace Admin only) gives the
answer for your instance, read from the running system.

**One declared jurisdiction per deployment.** What matters for Chapter V is the country
whose law applies. The primary region is set by one IaC variable (`azure_location` /
`aws_region`) and declared to the app as `DEPLOYMENT_REGION`. The app's value is a
declaration, not a verification: software cannot confirm where its database sits. When unset
it is reported as `null`, so a reviewer sees a gap rather than a guess. This page does not
list any deployment's regions; read them from the running instance.

### Where each resource sits

Every resource is in the declared region, except where noted:

| Resource | Region | Holds customer data? |
|---|---|---|
| PostgreSQL, secret store, compute | The declared region | **PostgreSQL holds the data**: suites, checks, results, and the incidental personal data in failing-row samples. The secret store holds credentials. Compute holds data in transit only |
| Telemetry (Application Insights, CloudWatch, or OTLP) | The sink's region, chosen by the operator | Operational metadata, redacted at the logger |
| CloudFront (AWS) | Global edge | **No.** Only fingerprinted static assets (`/assets/*`) are cached. No API response is stored at an edge |
| WAF web ACL (AWS) | `us-east-1`, always | **No.** Rule configuration only. CloudFront-scoped ACLs exist only in `us-east-1` |

### Shared resources in another region

The Azure stack can attach to an existing database server or Container Apps environment.
Their region was then chosen by whoever created them, and the stack checks it:

- **A shared Container Apps environment** must be in `azure_location`. A `postcondition` in
  `aca.tf` fails the plan otherwise, with no override, because every app and job inherits
  the environment's region.
- **A shared database** is compared by a `check` block in `postgres.tf`, which warns rather
  than blocks. To record an accepted exception, set `shared_pg_expected_location`; it
  defaults to `azure_location`, so a single-region deployment sees no warning.

Judge an exception by **jurisdiction, not region**. Two regions in one country involve no
Chapter V transfer. Two regions across an adequacy boundary do.

### What can move data out

**DataQ sends nothing to its authors.** There is no licence check and no update check, and
usage telemetry is off unless both the operator and an Admin turn it on. A deployment calls
only the services its operator configures: datasources, identity provider, orchestrators,
and the destinations below.

`GET /api/v1/admin/deployment` lists each of these, including the ones switched off, so a
reviewer can see each was considered:

- **Alert delivery:** Teams, Slack, email and generic webhooks carry check names, statuses
  and, when included, *redacted* sample values. The destination is operator-configured.
- **Telemetry:** traces and logs to an operator-chosen sink, redacted at the logger.
- **Usage telemetry:** off by default. Recorded only when the operator sets `TELEMETRY_SINK`
  (`file` or `otlp`) **and** an Admin opts in under **Admin → Settings**. It carries event
  names, counts and fixed-vocabulary attributes only (check kind, datasource type, page
  route, outcome), validated in code against a published list. Never a table or column
  name, SQL, suite or check name, email or credential. See
  [ADR 0050](../adr/0050-usage-telemetry.md).
- **MCP AI clients:** `/mcp` serves run results, redacted samples and check configuration
  to any AI client holding a valid PAT. The model provider behind that client is chosen by
  the token holder, outside DataQ's knowledge.
- **LLM features:** DataQ calling a model itself. Off until an Admin configures a provider:
  Anthropic, an OpenAI-compatible endpoint, or Snowflake Cortex (which runs inside the
  Snowflake account of a chosen connection, under its credential; an account with Cortex
  cross-region inference may process the prompt in another region). What each feature
  sends:
    - **SQL generation:** the target's column names, plus null rate and distinct count per
      column if the caller asks for the profile.
    - **Check suggestions:** column names, null rate, distinct count, min and max, and the
      five most frequent values of each column not marked sensitive. An unclassified
      free-text column is not masked, so its most common values do leave the deployment.
    - **Root-cause narratives:** the stored evidence card (identifiers, statuses, metric
      values), plus the triggering check's observed and expected values, both held to the
      same masking floor as every other results surface.

  **Never raw sample rows**, on any path. Every call, including the Admin test probe, is
  recorded with the requester and token counts.
- **Sign-in email:** sign-in codes to user addresses through the configured SMTP relay.
- **Secret store:** credentials in Key Vault, Secrets Manager or OpenBao. Not customer
  data, but it unlocks the systems that hold it.
- **OpenLineage emission:** when configured, a start and an end event per suite run to an
  operator-chosen endpoint: dataset, job, check and column names, statuses, the checks' numeric
  limits, and what each check measured as a count, percentage, age or score. Never a sample, a
  column's value or an aggregate of one (such as a sum or a maximum), or custom SQL.
- **Tamper anchor:** when configured, the audit chain head (a SHA-256 hash, a label, a count
  and a timestamp) and scrub receipts, to an operator-chosen webhook or object store. Never
  an event's actor, action or payload.

Deploying into another jurisdiction is a variable change, not a fork. DataQ does not verify
the result; that remains the deploying organization's attestation.

## Compliance — GDPR / CCPA-CPRA / HIPAA

This maps the controls above onto the main data-protection regimes. It is not a
certification: DPAs, BAAs, DPIAs, consent, lawful basis and breach process are the deploying
organization's.

### Roles & deployment model

DataQ is customer-deployed software, not hosted SaaS. So:

- **The deploying organization is the controller** (GDPR), covered entity (HIPAA) or
  business (CCPA). It chooses the region, owns the warehouse data, holds any LLM credential,
  and carries the consent, lawful-basis, DPA and BAA obligations.
- **DataQ, the software, provides processor-grade technical controls:** security of
  processing, minimization, deletion, and auditability.

Personal data appears in DataQ only incidentally: in failing-row samples, and in a
set-type check's list of observed values. There is no people database. HIPAA applies only
when DataQ is pointed at PHI; GDPR only to EU personal data.

### Per-regulation summary

| Regulation | Applies when | Controls |
|---|---|---|
| **GDPR** | EU personal data in scope | Redaction at storage and in logs; retention limits; access audit trail; data-subject export and erasure; declared residency ([Data residency](#data-residency)) |
| **CCPA / CPRA** | California residents' data, above the "business" threshold | No sale of data; deletion by retention and the erasure request; right to know by the export request |
| **HIPAA** | The customer processes PHI | Encryption in transit and at rest ([Encryption](#encryption)); access control (roles and suite grants); audit controls ([Audit log](#audit-log-and-tamper-evidence)). A BAA remains the deploying organization's obligation |

### Data-subject rights (export / erasure)

DataQ has no table of people, so a subject is identified the way your warehouse identifies
them: by an Admin-only `(column, value)` request.

- `POST /api/v1/admin/data-subject-requests/export` returns every matching sample cell
  **unredacted**, across every suite, and writes an access audit event.
- The erasure request removes only the matching row or cell; the rest of a sample stays.
- Both also reach stored incident evidence, which sits outside the retention clock, and
  report result and incident matches separately. Both run synchronously and are audited.

Details and a verification walkthrough are in the
[data-subject-rights runbook](compliance/data-subject-rights-runbook.md). Your own warehouse
stays your responsibility; this covers only what DataQ captured.

### Audit log and tamper-evidence

**What is recorded.** Every configuration change (connections, suites, checks, schedules,
trigger bindings, shares, API keys, roles, members, channels, settings) writes an `audit_events` row in the same transaction as the
change, with actor, before and after, and `request_id`. Reads of regulated data are recorded
too: run results with samples, comparison downloads, live probes, and data-subject exports.
Read events are written best-effort, so a failed write is logged (`audit_access_write_failed`)
rather than blocking the read. Admins query the log at `GET /api/v1/admin/audit-events`.

**Append-only, with limits.** The app's database role has `UPDATE` and `DELETE` revoked on
`audit_events`. That stops accidental changes from the app only: the table's owner can grant
the privileges back, and the retention sweep does so by necessity.

**Hash chain.** Every event is chained to the one before it.
`GET /api/v1/admin/audit-events/verify` (Admin only) recomputes the chain and reports the
first break, and a daily task runs the same check. A copy of an event filed under the
original's hash, or links that loop back on each other, also count as a break. Each retention
purge checkpoints the boundary first, so a purge reads as clean. The check walks back from the
newest event and then compares what it reached with every hashed event in the table. Events
outside the chain (a fork, or a hashed row inserted directly) are counted, listed and reported
as **broken**. An event dated before the last purge's cutoff is left out of that comparison: the
next purge deletes it. An event with **no hash** counts as written before hashing shipped only
if it is dated before the chain started, or within a day after (a rolling upgrade can still run
the older code). A later one is counted, listed and reported as **broken**. The start is the
oldest hashed event, or the cutoff of an earlier purge that deleted hashed events. An unhashed
row inserted with a date before that start still reads as history: the defence there is a
backup or a published chain head.

**External anchor.** Someone who can write the whole table could recompute the chain from
their edit onward. The defence is to publish the chain head outside the database, daily and
before every purge. This is **off by default**; a regime that needs a provably unaltered log
must configure one:

- **`TAMPER_ANCHOR=webhook`:** the head, HMAC-signed, posted to an endpoint you control.
  DataQ never reads it back.
- **`TAMPER_ANCHOR=object_lock`:** the head written as a write-once object, to S3 Object
  Lock (AWS or an S3-compatible store that supports it, such as MinIO) in `COMPLIANCE` or
  `GOVERNANCE` mode, or to an Azure immutable blob, kept for
  `TAMPER_ANCHOR_OBJECT_LOCK_RETENTION_DAYS` (default 365). The credential lives in the
  secret store under `TAMPER_ANCHOR_OBJECT_LOCK_SECRET_NAME`, and an incomplete
  configuration refuses to boot. DataQ reads these back: verification reports each
  published head as **present**, **purged** (older than the last retention sweep, expected)
  or **missing** (a database restored to before it, or a rewritten chain). An unreadable
  store is reported as **unavailable**, never as "nothing published", and the daily check
  logs either at ERROR. The S3 path is tested against MinIO; AWS Object Lock and Azure
  immutability are exercised through the SDKs' documented calls, not a live account.

A failed publish is logged at ERROR and recorded on the purge checkpoint as not anchored. It
never blocks the retention sweep.

**The one exception to append-only: an audited scrub.** A check event's settings can be
scrubbed down to the column it tested, by a check-version redaction or by an Admin for one
event (`POST /api/v1/admin/audit-events/{id}/scrub`). Nothing else can be scrubbed.

- The row keeps its hash, so the chain and every anchored head still verify.
- Each scrub writes its own chained `audit_event.scrub` event with the row's hash, the hash
  of its new content, the reason and the actor. Never the value.
- Verification accepts a row that no longer matches its hash only against such an event,
  and reports how many rows rely on one. Any other change is a break. A row that already
  fails verification cannot be scrubbed.
- The scrub grants itself `UPDATE` on the payload columns for its own statement only.
- Each scrub publishes a receipt to the anchor. With `object_lock`, verification reports a
  scrub event with no matching receipt as a mismatch. Scrubs are judged by their position in
  the chain, not their stored time, so a forged scrub cannot date itself out of the check;
  scrubs chained before the first published head are not judged. With `webhook`, your sink
  holds the receipts. With no anchor, a scrub is exactly as trustworthy as the database.

### Organizational artifacts

Templates for the parts of compliance that are organizational:

- [Sub-processor / third-party disclosure](compliance/sub-processors.md): every external
  service the software can send data to.
- [DPIA input sheet](compliance/dpia-input-sheet.md): the personal-data inventory only the
  software can supply.
- [Breach-notification runbook](compliance/breach-notification-runbook.md): a procedure and
  a template.
- [DPA / BAA templates](compliance/dpa-baa-templates.md): with technical annexes, marked
  **counsel review required**.

## Reporting a vulnerability

Report suspected security issues privately to the maintainers rather than in a public issue.
