# ADR 0041 — History & audit posture for v1.x+: one append-only audit log; no soft-delete; cascade stands

- **Status:** Accepted
- **Date:** 2026-08-13
- **Deciders:** @TheurgicDuke771
- **Amends:** ADR-0020 (decision 6 flips deferred → accepted; decisions 1/4/5 are re-affirmed on new evidence)
- **Related:** ADR [0020](0020-history-and-audit-strategy.md) (the v1 posture this closes out), [0027](0027-suite-permission-model-workspace-admin.md) / [0033](0033-workspace-roles-rbac.md) (the grants an audit log has to record), [0034](0034-asset-entity-openlineage-identity-lineage-pull.md) (accrete-not-delete for assets/lineage; machine-written rows), [0039](0039-openbao-self-hosted-secret-backend.md) (secrets live behind the `SecretStore`, never in a DB row); this decision, the data-*access* audit trail (gap G1, phase 2 of decision 3), the erasure work (gap G2), and the delete-path FK work; the maintainers' compliance-posture register (not published)

## 1. Context — what changed since ADR 0020

ADR 0020 (2026-06-20) settled the v1 posture: per-entity **Type-4 snapshot tables** where config history has a concrete need (`check_versions`, then `connection_versions`), **no SCD-2**, **no soft-delete**, **cascade-delete accepted**, and a cross-entity audit log **deferred, not rejected** — "the right tool if/when *who changed this credential/share, and to what* becomes a requirement."

That requirement has arrived, from two directions at once:

- **Compliance.** The maintainers' posture audit names the missing audit trail **gap G1** — the single hard blocker for any PHI deployment (HIPAA §164.312(b)) — and says in as many words: *revisit ADR 0020*. G1 is scheduled (v1.1 W7 stretch), so the substrate decision has to land ahead of it or G1 invents its own.
- **Authz surface growth.** ADR 0027 made the workspace-admin an implicit admin on **every** suite — so a suite share is now the finest-grained grant there is, and **granting or revoking one leaves no trace of any kind today** (`share_service.py:176`, `POST`/`DELETE /suites/{id}/shares`). ADR 0033 will add a stored, mutable `users.role` on top (**unbuilt** — there is no `users.role` column and no role-change route yet; workspace-admin is still the `WORKSPACE_ADMIN_EMAILS` env allowlist, changed by redeploy). ADR 0033 §7 already names a durable record of role changes as a requirement, so the substrate has to exist before that slice lands, not after.

### Verified state of the four claims raised in this decision (2026-08-13, against `main`)

| # | Claim | Verdict |
|---|---|---|
| 1 | `check_versions.check_id` is `ondelete=CASCADE`, so history dies with the check (and with its suite) | **Confirmed** — `models.py:751`; `connection_versions.connection_id` is the same (`:547`). `changed_by` is `SET NULL` on both (`:776`, `:560`), so a snapshot outlives its author but never its entity. |
| 2 | No general audit log | **Confirmed** — no table carries `(actor, action, before, after, ts)`. The nearest neighbours are ownership-only `created_by` columns (there is **no `updated_by` anywhere**), `incidents.acknowledged_by`/`resolved_by_user_id`, and `api_keys.last_used_at`, whose own comment reads "telemetry, not an audit ledger" (`api_key_service.py:41`). The request log line carries `method`/`path`/`status` and **no principal** (`main.py:221-260`). |
| 3 | All deletes are hard deletes; "a deleted connection orphans the meaning of past runs" | **Half stale.** Hard deletes confirmed — 8 `session.delete` sites, **zero** `deleted_at`/`is_deleted`/`archived` columns in `backend/app` or in any of the 47 migrations. But the connection half of the motivation was closed by an earlier fix: `delete_connection` refuses with a **409** while any suite runs against the connection (`connection_service.py:915-923`) or any comparison check names it as source (`:924-936`), with a TOCTOU `IntegrityError` backstop. **A connection can no longer be deleted out from under its runs.** What remains is *suite* deletion, which cascades checks → runs → results and is irrecoverable. |
| 4 | No SCD Type 2 anywhere | **Confirmed.** |

So the honest remaining scope of this decision is narrower than when it was filed: **(b)'s headline motivation has already been met by a cheaper mechanism**, and what is actually missing is the record of *deliberate acts by a principal* — which is (c).

This decision put four options on the table: **(a)** preserve `check_versions` history past its check's deletion, **(b)** soft-delete for connections/suites so run lineage survives, **(c)** one cross-entity audit log (`actor, entity_type, entity_id, action, before, after, ts`), **(d)** full SCD Type 2. Verdicts follow, one per numbered decision.

## 2. Decision

### 1. (c) **Accepted.** One append-only `audit_events` table, and it is the substrate the data-access audit trail (G1) fills in — not a second mechanism.

```
audit_events(
  id, occurred_at,
  action_class,            -- 'config' (phase 1) | 'access' (phase 2, G1)
  action,                  -- 'check.update', 'share.grant', 'connection.reauth', …
  entity_type, entity_id,  -- NO foreign key. See below.
  actor_user_id → users.id ON DELETE SET NULL,
  actor_kind,              -- user | pat | webhook  (see below — NOT 'system')
  actor_label,             -- denormalized identity at time of action
  before JSONB, after JSONB,
  request_id
)
```

**`entity_id` deliberately carries no foreign key.** An FK leaves two options, both self-defeating: cascade (the audit row dies with the entity — exactly the failure this table exists to fix) or restrict (the audit log makes deletion impossible). The in-repo precedent is `check_versions.source_connection_id`, a plain UUID with a deliberate no-FK comment (`models.py:765-768`). This is the structural property that lets one table answer what a Type-4 snapshot table **cannot**: the delete event itself.

**`actor_kind` has no `system` value, deliberately.** A webhook is an *external* principal (the orchestrator) and a PAT is a user's, but decision 1 below rules out machine-written rows entirely — so a `system` value would have no legitimate producer and would exist purely as an invitation to smuggle routine machine writes in under it. Add it only when a config-changing act by DataQ *on its own authority* actually exists, and name that act in the same change.

**Phase 1 (this decision) is config/action events. Phase 2 (gap G1) is data-read events, on the same table**, discriminated by `action_class` so retention, indexing and — if read volume ever demands it — physical partitioning can diverge per class without a second schema, a second authz gate, or a second redaction seam. G1 does **not** get its own table; it gets rows.

**The two phases have opposite latency contracts, and that is deliberate.** A phase-1 event is written **inside the mutation's own transaction**: if the audit write fails, the mutation rolls back, so an applied change and its record can never diverge (fail-closed, and the change that "isn't recorded" also didn't happen). A phase-2 read event must **not** sit in a read's critical path (G1's own AC-3 forbids the regression); how it gets off the path is G1's decision, not this one.

**Audit = deliberate acts by a principal.** Machine-written rows are explicitly out: a run insert, a `lineage_edges` refresh, an `assets.last_seen` bump, an inventory sync, a retention purge, **and the bulk-DML deletes** (the asset sweep, the sample-failure purge, the OTP-code and lineage-edge prunes). Auditing those would bury the actor-attributable events in noise. This is also why the "8 `session.delete` sites" of §1 is the **ORM** delete surface only — the bulk-DML deletes bypass both `session.delete` and the route-table guard of decision 8, correctly, because no principal issued them. The one existing exception stays where it is: the retention purge already stamps `results.sample_failures_purged_at`.

### 2. (a) **Rejected as stated; the need is met by decision 1.**

No `RESTRICT`, no `SET NULL`, no tombstone on `check_versions.check_id`. Each of the three shapes this decision proposes is worse than the audit log at the job:

- `RESTRICT` makes a check with history undeletable, and *every* check gets a version on create — i.e. nothing would ever be deletable.
- `SET NULL` leaves orphan rows with no entity to identify them; this decision itself concedes they would need "self-contained identity" — a denormalized name/suite copy. That is a second audit log, scoped to one entity, with worse ergonomics.
- A tombstone is soft-delete for checks only, carrying all of (b)'s costs across none of its breadth.

The audit log records **create/update/delete for every entity, with before/after**, so the full edit history of a deleted check is reconstructible from it — including the final state, which is the one thing a cascading Type-4 table structurally cannot retain. **Cascade-delete (ADR 0020 §4) stands, now for a positive reason rather than an accepted cost.**

The two mechanisms keep distinct jobs, and the split is the point: **Type-4 tables are the product feature** (the version-history drawer, restore — they must be joinable, queryable-by-`version_no`, and safe to expose through the read API); **the audit log is the durable record** (append-only, admin-gated, outlives its entity). Only one of them needs to survive deletion.

### 3. (b) **Re-deferred — and the deferral is narrower and better-argued than ADR 0020's.**

No `deleted_at` on `connections`, `suites`, or anything else. Three reasons, in ascending order of force:

1. ADR 0020's original reason still holds and has *grown*: a `deleted_at IS NULL` predicate on every read, across a query surface that has since gained assets, lineage, incidents, rollups and scorecards.
2. **The column is the easy part; "deleted means inert" is the work.** A soft-deleted connection still owns a live SecretStore credential and still has `*_secret_name` refs (`connection_service.py:938-946`); a soft-deleted suite still matches trigger bindings, schedules, and the beat dispatcher. Every one of those needs an explicit rule, and each is a place to get it silently wrong.
3. **A delete that does not delete is a compliance liability, not a compliance feature.** GDPR Art 17 erasure (gap G2) wants the opposite of what soft-delete provides. Adding soft-delete to satisfy an audit requirement would create work for the erasure requirement filed one gap below it.

**What the real need gets instead:** the connection half is already solved (409 guard, §1 claim 3). The suite half — an irreversible, silent destruction of every run and result — gets the audit log's delete event (**what** was destroyed, **by whom**, **when**) plus a delete confirmation that states the blast radius before the fact (follow-up filed). That is honesty about an irreversible action, which is what was actually missing; it is not undo, and this ADR does not pretend otherwise.

### 4. (d) **Rejected permanently, not deferred.**

ADR 0020's rationale is unchanged — SCD-2 makes the entity id non-unique, which breaks every FK in a richly-linked OLTP graph, and its cost is dominated by permanent maintenance (a temporal predicate on every read, every new column mirrored, unbounded growth, a close-then-insert concurrency surface). Two things since make it worse, not better: the entity surface a Type-2 mirror would have to track column-for-column has grown (`check.dimension` per ADR 0038, `check.engine` per 0036, the asset/incident tables per 0034), and the question SCD-2 was proposed to answer is now answered by decision 1 at a fraction of the cost. Recorded as **closed**, so it is not re-litigated.

### 5. Which entity gets which treatment

| Entity | Config history (Type-4) | Audit events (phase 1) | Delete posture |
|---|---|---|---|
| `checks` | ✅ `check_versions` (exists) | create · update · delete · restore | direct delete **+** CASCADE from suite — **stands** |
| `connections` | ✅ `connection_versions` (exists) | create · update · **reauth/credential rotation** · delete | direct delete, behind a 409 guard while suites/comparison-source checks exist |
| `suites` | ❌ none, and none added — the audit log covers it | create · update · **target change** · delete | direct delete, cascades checks/runs/results |
| `shares` (ADR 0027 grants) | ❌ | ✅ **grant · revoke — the highest-value rows in the table, and un-recorded today** | direct delete **+** CASCADE from suite and from user |
| `users` | ❌ | ✅ provision/signup (ADR 0032) · profile update · delete | **no delete path exists** — three `created_by` FKs lack `ondelete`; sign-in/sign-out session lifecycle is deliberately **out of phase 1** |
| `users.role` (ADR 0033 — **shipped** 2026-08-16) | ❌ | ✅ **role change** — wired in phase 1. This row read *"⏳ prospective … unbuilt"* when the ADR was written on 2026-08-13 and was overtaken three days later: `users.role` and `PATCH /admin/users/{id}/role` shipped, emitting a structured **log line** and nothing durable, while ADR 0033 §7 names a durable record as a requirement. The ADR's own precondition — *the substrate must precede the slice* — was therefore missed in the other direction, so the event was wired here rather than deferred again. A refused change (last-admin guard, unknown user, no-op) writes **no** row: the audit write is same-transaction, so a rejected change leaves nothing behind | — |
| `trigger_bindings`, `schedules`, `suite_notifications` | ❌ | ✅ create · update · delete | direct delete **+** CASCADE from suite |
| `api_keys` (ADR 0026) | ❌ | ✅ mint · revoke — **never** the token or its hash | revoke-in-place **+** CASCADE from user |
| `assets` (ADR 0034) | ❌ | ✅ **metadata mutation only** (owner, description) | **bulk-DELETE swept** once `last_seen` goes stale (`asset_service.py:297`) — a machine write, not audited. ADR 0034's "not deletes" phrasing describes the *posture*, not the mechanism; the rows do go. |
| `incidents` | ❌ (has its own actor columns) | ✅ acknowledge · resolve | CASCADE |
| `runs`, `results` (incl. the `sample_failures` / `observed_value` columns), `lineage_edges` | ❌ | ⏳ **phase 2 = read events (gap G1)** — machine *writes* are never audited | CASCADE |

**`suites` deliberately gets no Type-4 table.** ADR 0020 set the bar at "a concrete need"; the suite's version-history need was never product-driven (there is no suite version drawer), and once the audit log exists, adding one would be a second record of the same events. Recorded as a decision, not an omission.

### 6. Redaction of `before`/`after` payloads

An audit payload is a **JSONB write that never passes through structlog**, so CLAUDE.md §10's standing rule — *redact at the logger, not the call site* — does not cover it. Saying so explicitly matters: assuming coverage here is exactly the shape of a prior incident, in the one place the project's own rule genuinely does not reach.

1. **Allow-list per entity type, never `dict(row)`.** A deny-list fails open the moment a column is added — the same shape as an earlier incident, where a change silently classified every check in prod. Phase 1 reuses the field sets the Type-4 snapshot builders already declare (`record_check_version`, `record_connection_version`), so there is **one** serializer per entity and it is already reviewed for secret-safety.
2. **No secret values, ever — including "redacted in place".** They are not in the DB to begin with: `connections.config` holds `*_secret_name` **pointers** and `secret_ref`, never a credential (`connection_service.py:127-146`; the `iceberg.py:143-159` validator rejects a password embedded in a URI at the door). A `connection.reauth` event therefore records **that** the credential rotated and **which pointer** — never a before/after of the value. This positively records the event ADR 0020 §3 left unrecorded, without weakening §3.
3. **No warehouse data, in either phase.** `results.sample_failures` and `results.observed_value` are the incidental PII/PHI stores; copying them into an append-only table with a *longer* retention would silently defeat the retention purge and the G2 erasure path. Phase-2 read events record **which** result was read, never **what** it contained.
4. **Reuse the credential subset of `_PII_KEYS` as a final pass — not the whole set.** `_PII_KEYS` contains `name`, `display_name` and `user_id` (`logging.py:66-68`), which are tuned for log lines and are actively wrong here: `name` is the *content* of a rename event and `actor_label` is the *point* of the actor record. So the belt-and-braces pass uses the credential keys only (`password`, `secret`, `token`, `api_key`, `private_key`, `passphrase`, `catalog_secret`, …) plus `_scrub_secret_strings`, with a drift guard pinning that subset to `_PII_KEYS` so it cannot silently shrink (the same arrangement `logging.py:100-104` already uses for the `dq_live_`/`dq_sess_` prefixes).
5. **The actor is itself personal data.** `actor_user_id` is `SET NULL` (the event outlives the user) and `actor_label` is denormalized so attribution survives that null. The G2 tension is real and named here rather than discovered later: an Art-17 erasure must be able to **pseudonymize `actor_label` in place** while keeping the event and its timestamp. The machinery belongs to the G2 erasure work; the column shape that makes it possible is this ADR's.
6. **Payload cap with loud truncation.** A custom-SQL body or a `schema_drift` baseline can be large; the payload is capped and a truncation marker is stored. No silent caps — the same rule as ADR 0040 §5.

### 7. Append-only is a guard against accidental mutation — **not** tamper-resistance, and the difference is recorded

No UPDATE or DELETE code path in the app beyond three named ones, **plus** `REVOKE UPDATE, DELETE ON audit_events FROM dataq_app`.

**What that buys, stated honestly, because an earlier draft of this section overclaimed it.** The deployed app owns its schema: the Azure stack creates the database `OWNER dataq_app` and hands the migrate job the *same* `DATABASE_URL` as the api and worker, so Alembic will create `audit_events` owned by `dataq_app` — and a table's owner can `GRANT` the privileges back in one statement, or `TRUNCATE`/`DROP` it regardless of any grant. The REVOKE therefore stops an accidental in-app `UPDATE`/`DELETE` (a stray ORM call, a careless bulk statement) and nothing stronger. It is worth doing and it is not tamper-evidence.

**Splitting the role to make it stronger is explicitly rejected.** A second, less-trusted role in the `dataq` database is precisely what the project's standing Postgres constraint forbids: the referential-integrity check runs implicit casts as the *referenced table's owner*, an unpatched escalation whose whole mitigation is that `dataq_app` is the only role in there. Buying weak tamper-resistance at the price of that mitigation is a bad trade, and the trade is named here so the phase-1 build does not discover it. **Retention therefore runs as `dataq_app`** — a dedicated maintenance task on its own clock (`AUDIT_RETENTION_DAYS`, default 365), deliberately **not** coupled to `sample_failures_retention_days` (they protect opposite things: one keeps a record, the other destroys one) — with the ownership caveat above understood rather than papered over.

Real tamper-evidence — G1's word — needs cryptographic chaining anchored *outside* the database, and is **deferred to G1** where the requirement actually lives.

### 8. Coverage cannot rest on remembering the call site

48 POST/PATCH/PUT/DELETE routes exist under `backend/app/api/v1/`, plus MCP tools, webhook receivers and beat tasks. That 48 is the **denominator the guard scans, not the work**: many are not config mutations at all (`POST /suites/{id}/run`, `POST /connections/test`, `POST /runs/{id}/cancel`, the `auth/otp/*` endpoints) and belong on the exemption list. An explicit service-layer call at each real mutation is the right mechanism — it is the only one that can distinguish a principal's intent from a machine write, per decision 1 — but a new endpoint that forgets it is invisible.

The guard is a test that enumerates FastAPI's **route table** (`app.routes`, filtered to POST/PATCH/PUT/DELETE under `/api/v1`) and asserts each has audit coverage or sits on an explicit, justified exemption list. Enumerating the route table rather than an audit registry is the load-bearing part: ADR 0039's orphan-secret sweep shipped an introspection guard that iterated *the models already registered with it*, making a new model invisible to the very check meant to catch it. A route appears in `app.routes` whether or not anyone remembered the audit.

## 3. Consequences

**Positive**

- One additive, backward-compatible table answers every question this decision raised, plus the credential-rotation gap ADR 0020 shipped as a known hole, plus the share-grant history ADR 0027/0033 created a need for — with no FK redesign, no read-path predicate, and no change to any existing table.
- Gap G1 becomes an *increment* (rows + a non-blocking write path) instead of a parallel mechanism. The compliance-posture doc's *"Revisit ADR 0020"* instruction is **answered here**; the doc itself is edited in the phase-1 build (its G1 entry still points at 0020 and still says "v2.x target", while G1 now sits in the v1.1 W7 milestone). A decision is not discharged by another document asserting that it is.
- The Type-4 tables keep doing the one job they are good at, and stop being asked to be an audit trail they structurally cannot be.
- Portable: a plain table, no Postgres temporal features, no extension — BYOL-safe per ADR 0013/0031.

**Negative / accepted**

- **History is still lost on entity deletion in the *product* surface.** The version drawer for a deleted check is gone; only the audit log (admin-gated) can reconstruct it. Accepted — the audience for "what did this deleted check look like" is an auditor, not the check's editor.
- **Suite deletion remains irreversible and destroys runs/results.** The audit log records it; it does not undo it. This is the honest residue of rejecting (b).
- **Every mutation path grows an explicit call.** Mitigated by decision 8, not eliminated — a beat task or MCP tool added outside the HTTP route table is still on the author.
- **A write amplification on the mutation path**, and a same-transaction failure mode: a broken audit write fails the mutation. Deliberate (fail-closed), and the reason phase 2 is not allowed the same contract.
- **The audit log retains a record about a deleted entity and a deleted user.** That is its purpose and it is in tension with erasure; decision 6.5 names the pseudonymize-in-place requirement so the G2 erasure work inherits a solvable problem rather than a contradiction.
- **Three `created_by` FKs still have no `ondelete`** (`connections.created_by`, `suites.created_by`, `schedules.created_by` — `models.py:393/617/1013`; these are the only three `users.id` FKs lacking one), latent only because v1 has no user-delete API. G2 erasure will make them live; filed as its own follow-up rather than left as residue of the earlier fix.
- **Append-only is not tamper-proof**, and decision 7 says so out loud rather than implying otherwise: `dataq_app` owns the table and can re-grant what the `REVOKE` removed, and splitting the role is rejected on a stronger security constraint. An operator who needs true tamper-evidence needs G1's external anchor.

## 4. Alternatives considered

- **Auto-audit via SQLAlchemy event listeners / `SQLAlchemy-Continuum`** — rejected. It audits *flushes*, which cannot tell a principal's deliberate act from a `last_seen` bump, an inventory sync, or a result insert; the signal would drown on day one. It also re-imports the SCD-2 maintenance tax decision 4 rejects.
- **`updated_by`/`updated_at` columns on every entity** — rejected. Type-1 by construction (one actor, overwritten), no action verb, no before/after, and nothing survives the delete. It is strictly less than the audit log at comparable cost.
- **A separate `access_events` table for the G1 read-audit work** — rejected, and it was the closest call. Read volume and mutation volume differ by orders of magnitude and want different retention. But `action_class` gives them different retention and different indexes inside one table, while a split would duplicate the authz gate, the redaction seam, the admin query surface and the tamper-evidence story — and would make "everything that happened to this suite" a UNION. If read volume ever demands separation, partitioning by `(action_class, occurred_at)` is a physical change that touches no API.
- **Structured logs as the audit trail** — rejected, and worth recording because it looks free. Logs are redacted by design (that is the whole point of `_PII_KEYS`), carry no principal on the request line, and live in a retention-managed telemetry sink outside our control. The compliance-posture doc already states this: PII redaction is precisely why logs cannot serve as the audit trail.
- **Soft-delete + an audit log** — rejected as redundant for the audit need and harmful for the erasure need; decision 3.
- **Postgres temporal tables / `periods` extension** — rejected. Extension dependency, contra BYOL portability (ADR 0013/0031), and it implements the SCD-2 semantics decision 4 rejects on their merits.

## 5. Follow-ups filed

- **Phase 1 build**: `audit_events` + the service seam + config-mutation coverage + the route-table guard + the `REVOKE` grant.
- The three `created_by` FKs with no `ondelete` (residue of an earlier fix; live once G2 erasure lands).
- Suite-delete confirmation must state its blast radius (the mitigation that makes rejecting (b) honest).
- **Phase 2** (gap G1), unchanged in scope, now landing on this table rather than inventing one.

## 9. Addendum — tamper-evidence

Decision 7 named the residual honestly: `REVOKE UPDATE, DELETE` guards against
accidental in-app mutation, not an operator with direct database access. This
addendum closes that residual with a hash chain plus an external anchor,
answering the four open questions raised before building.

**Threat model, stated explicitly rather than implied.** The chain plus anchor
defends against an actor with direct database read/write access who edits or
deletes `audit_events` rows outside the app — a compromised credential, a rogue
query, a doctored restore — **provided the anchor is configured and lives under
different control than the database.** It does **not** defend against an actor
with deploy/application-code access, who can disable hash computation or
redirect the anchor target. And the chain alone, unanchored, proves nothing to
an attacker who can also write the whole table: they can recompute it forward
from wherever they edit. `TAMPER_ANCHOR` defaults to `none` — the chain is
still computed and still catches an accidental or narrowly-scoped edit, but an
operator whose regime requires provable tamper-evidence must configure the
anchor.

**Mechanism.** `audit_events` gains nullable `prev_hash`/`row_hash` columns —
nullable and NOT backfilled, matching decision 6's redaction-allow-list
discipline: retroactively hashing pre-existing rows would only look like
evidence, since an attacker who tampered before this shipped could recompute a
"valid" retroactive chain too. The chain starts at the first event written
after this ships. A singleton `audit_chain_state` row tracks the current head,
locked via `SELECT ... FOR UPDATE` in a `Session`-level `before_commit` hook
(not inside `audit_service.record()` itself — that function's own
never-flush-never-commit contract, tested by
`test_record_adds_to_the_caller_transaction_and_never_commits`, stays intact;
hooking commit gets the identical fail-closed guarantee without `record()`
knowing anything about hashing).

**Two review-caught defects are worth recording, because both would have
shipped a false-positive tamper detector — the worst failure mode for a
control an operator is meant to trust.**

1. **Hashing `actor_user_id`/`actor_label` is wrong**, and this was caught by
   a real cross-session test, not reasoned out in advance: decision 6.5 above
   already documents both fields as mutable by design — `actor_user_id` is
   `ON DELETE SET NULL`, and `actor_label` is the field G2 erasure
   pseudonymizes in place. A first cut of the hash chain included both. A
   routine user deletion (via a real FK cascade, never through `record()`)
   then flipped `actor_user_id` to NULL on an already-hashed row, and
   `verify_chain` reported every downstream event as tampered. `_HASH_FIELDS`
   excludes both; only genuinely immutable columns are hashed.
2. **Verification must walk the chain's actual links, not sort rows by
   `occurred_at`.** Postgres `now()` (the column's `server_default`) reflects
   a transaction's START time, not its commit time — two overlapping
   transactions can begin in one order and get chained, by the FOR-UPDATE-
   serialized `before_commit` hook, in the other. An `ORDER BY occurred_at`
   verification pass reported false breaks under exactly that overlap.
   `verify_chain` instead starts at the recorded head and walks backward via
   `prev_hash` lookups — the links themselves are always correct, because the
   lock serializes their assignment to true commit order; only a
   timestamp-sorted READ of them was ever wrong.

**Retention interaction.** The sweep deletes the tail (oldest rows), never the
head, so the chain's most recent link is never at risk. Before each purge:
`write_purge_checkpoint` records the last-deleted row's hash and the first
surviving row's id, publishes that hash to the anchor, **then** deletes. The
pair is the chain link the purge cuts (amended 2026-12-13). It was first chosen
by `occurred_at`, but the events of one commit share a timestamp, so an
ordinary purge often named an unlinked pair and the next verification reported
a break. Where overlapping transactions put a row past the cutoff before one
older than it in the chain, the older row waits for the next purge, so a purge
strands no row. That wait is capped at one day. A row further out of order than
that (a server clock set back by days, or a forged row) is still deleted on
time, and verification may then report the gap as a break.
`verify_chain` treats a surviving row's `prev_hash` as legitimate if it
matches either a live prior row or a checkpoint's recorded hash — anything
else is a break. An anchor-publish failure logs loudly but never blocks the
purge, the same trade decision 6's phase-2 reads already make for their own
non-fail-closed contract.

**Rows beside the chain (added 2026-12-13).** A walk from the head proves every
row it reaches and says nothing about the others. The row hash is unkeyed, so
anyone with write access can insert a self-consistent row that no link reaches.
`verify_chain` therefore compares the rows it reached with all hashed rows, and
any left over makes the status `broken`: since a purge strands no row, DataQ
itself leaves none behind. Rows older than the last purge's cutoff are left out
of the count, because a purge in progress or the next one deletes them. After a
break the number is unknown, since the walk stopped early. The walk also no
longer ends at a checkpoint while the older rows are still there: it goes on
through them, so an unfinished purge verifies and a forged checkpoint hides no
edit behind it.

**Unhashed rows after the chain started (added 2026-12-15).** A row with no
`row_hash` used to count as pre-chain history whatever its date, so inserting
one was a way past the check above. The chain's start is now taken as the oldest
hashed row, or the cutoff of the oldest checkpoint that cut a link, whichever is
earlier. An unhashed row dated more than a day after it (the grace covers a
rolling upgrade) makes the status `broken`, with its count and the ids of the
newest in `late_unhashed_count` and `late_unhashed_event_ids`. Rows older than
the last purge's cutoff are left out, as above. No column records the start, so
the estimate can only err early: a forged checkpoint moves it back and reports
more. A row backdated to before the start still reads as history; only a backup
or a published head shows it.

**Verification tooling.** `GET /admin/audit-events/verify` (workspace-admin
gated) reports chain status, plus two daily beat tasks: `anchor_audit_chain_head`
(publishes the current head — dark by default, same posture as
`LINEAGE_PROVIDER`) and `verify_audit_chain` (logs `audit_chain_broken` at
ERROR on a detected break; does not, and cannot, auto-remediate).

**Explicitly out of scope**, recorded rather than silently narrowed: no
backfill of pre-existing rows into the chain (reasoned above); no alerting
integration for a detected break beyond the structured ERROR log; ~~no second
anchor implementation beyond the one HMAC-signed webhook~~ — the second class
shipped 2026-10-20, see the amendment below.

### Amendment (2026-10-20) — the object-lock anchor class

The seam held: `ObjectLockAnchor` is a second class behind `TamperAnchor`, not a
redesign. `TAMPER_ANCHOR=object_lock` writes each published head — the same
payload the webhook signs, plus `published_at` and `retain_until` — as its own
write-once object, `<prefix>/<utc-ts>-<head-hash>.json`, under **S3 Object Lock**
(`COMPLIANCE` or `GOVERNANCE` retention of `TAMPER_ANCHOR_OBJECT_LOCK_RETENTION_DAYS`,
via boto3 `put_object` with `ObjectLockMode` / `ObjectLockRetainUntilDate`; AWS or
any S3-compatible store that implements it, through the shared S3-compatible `endpoint_url` +
addressing-style seam) or as an **Azure immutable blob** (`upload_blob` with a
version-level `ImmutabilityPolicy` — `Locked` for COMPLIANCE, `Unlocked` for
GOVERNANCE — and an optional legal hold; the client comes from the ADLS
datasource's one credential-to-client door). The credential is read from the
`SecretStore` on every call under `TAMPER_ANCHOR_OBJECT_LOCK_SECRET_NAME`, handed
to the SDK as a connect argument and never placed in a URL; an incomplete
configuration fails the boot, the `_validate_secret_store` posture.

**What this class adds that the webhook cannot: read-back.** The webhook's value
is that DataQ does not control the sink, so DataQ never reads it. An object store
DataQ writes with retention is still outside the database's control — the lock is
enforced by the store, not by DataQ — and *can* be listed. `verify_anchors`
(surfaced as the `anchors` section of `GET /admin/audit-events/verify`, null for
`none`/`webhook`) reads the newest anchors and matches each head against the live
rows' `row_hash` plus the purge checkpoints' `last_deleted_row_hash`: **present**,
**purged** (its `as_of` predates the latest checkpoint cutoff a real sweep could
have written — one no later than `now - AUDIT_RETENTION_DAYS`, so a forged
far-future checkpoint row cannot launder missing anchors; with retention off,
nothing is purged), **missing** (a head the local chain never reaches — the restore the
backup/restore runbook relies on this to detect, or a rewritten chain) or
**malformed** (an object under the prefix DataQ did not write). Two honesty rules
carried over from ADR 0039: a store outage is its own state, `unavailable`, never
folded into `empty`; and the S3 listing walks **every object version**, because a
versionless `delete_object` on a locked bucket succeeds by writing a delete marker
that hides the current version from a plain listing while the locked version
underneath survives — verification must read the version, not the listing. The Azure
store lists blob versions for the same reason. The daily `verify_audit_chain`
task runs the same read-back and logs `audit_anchor_mismatch` (or
`audit_anchor_unverified`) at ERROR, so a restore is caught unattended; the
endpoint's top-level `status` stays the chain's own verdict and the anchor
verdict sits beside it in `anchors.status`, keeping the existing contract.

**Verification posture.** The S3 path was live-verified against MinIO with object
lock (bucket created `ObjectLockEnabledForBucket=True`): the object carries the
retention, `delete_object(VersionId=…)` inside the window is refused, a delete
marker does not hide it from read-back, and verify matches a real head and flags
a foreign one. `backend/tests/integration/test_object_lock_anchor.py` is the
opt-in lane (`OBJECT_LOCK_TEST_ENDPOINT`). Real AWS Object Lock and Azure
immutability are unverifiable without a cloud account; the Azure store is
unit-tested against the SDK's documented call shape only, and the docs say so.

Still out of scope: alerting on a detected break or mismatch beyond the ERROR
log and the admin surface; a per-object retention read-back (the payload records
`retain_until`, the store's own retention is not re-queried).

### Amendment (2026-11-08) — the audited payload scrub

**Problem.** Redacting a check version (ADR 0020 amendment, 2026-10-25) empties that
snapshot's `config`, but the `check.create` / `check.update` / `check.restore` /
`check.delete` events that carried the same value keep it in `before`/`after`, because
`_CHECK_FIELDS` includes `config`. Deleting a check cascades its versions, so the version
redaction cannot reach a deleted check's history at all. Connection payloads carry no config
and are not affected.

**Decision: one deliberate exception to append-only, a scrub of named payload paths.** The
row stays, along with every hashed column except the scrubbed values. Each scrub is a chained
audit event. When an anchor is configured, each scrub is also published to it. Decision 7's
"no UPDATE or DELETE code path" now names its three exceptions: the chain sealing
`prev_hash`/`row_hash` under a standing column grant (migration `0ef2edb2ea38`), retention's
DELETE, and this scrub's UPDATE of `before`/`after`/`scrubbed_at`. Each grants itself no more
than its own columns or statement.

1. **What can be scrubbed is an allow-list, per entity type: `check` → `config`, on either
   side.** A scrubbed `config` keeps `KEPT_CHECK_KEYS` (the tested `column`), exactly as a
   redacted version does, so masking and data-subject searches still find the event. The
   action, entity, actor, timestamps and every other payload key are never scrubbable. A new
   path needs an amendment, not a config switch.
2. **Two ways in.**
   - **Automatically, with a version redaction.** In the same transaction,
     `redact_check_version` scrubs every `check` event for that check whose `before.config`
     or `after.config` equals the version's config as it was before it was emptied. That
     covers the event that wrote the value and the one that edited it out. Matching is on the
     value the audit payload stores: the version's config is put through the audit
     serializer first, because the payload scrubs credential-shaped keys and strings and the
     version snapshot does not. An event that fails the precondition (4) is skipped and logged
     at ERROR, and the redaction still goes ahead.
   - **Directly, by a workspace admin, one event at a time**
     (`POST /admin/audit-events/{id}/scrub`, with a required reason). This covers what the
     automatic path cannot reach: a deleted check, and versions redacted before this shipped,
     whose config is already gone, so there is nothing left to match on.

   The automatic path rides the version redaction's own gate (the suite's owner or admin).
   That widens who can change the audit log beyond workspace admins. The scope is one check's
   events, and only a value equal to the one being redacted, which the actor could already
   read. The direct path is admin-only, like reading the log.
3. **The flag is a column, never a marker inside the JSONB**, the same rule as the
   version-redaction amendment. A nullable `scrubbed_at` column is added for display, so the
   audit page can say "scrubbed". Verification never trusts that column (see 4).
4. **The hash chain and anchors keep verifying, because `row_hash` is never rewritten.**
   - **Precondition.** The scrub refuses a row that does not currently verify, so it cannot
     launder a row that was already tampered with. A row verifies when its content recomputes
     to its stored `row_hash`, or, if it was scrubbed before, to the residual hash of the newest
     scrub event naming it that the chain walk reached and verified. A claim read straight from
     the table is never trusted: anyone who can write the table can write one. A second scrub of one row is normal: a `check.update` whose
     `before` is scrubbed when v1 is redacted has its `after` scrubbed when v2 is.
   - **A row from before the chain** (`row_hash` NULL, the oldest events) has no hash to
     protect, so it can be scrubbed. Its scrub event records NULL for both hashes, and the row
     stays in `unverifiable_legacy_count`: a scrub does not bring it into the chain.
   - **The `audit_event.scrub` event.** It is chained like any event, with
     `entity_type = 'audit_event'` and `entity_id` = the target. It records:
     - the target's `row_hash`;
     - the scrubbed paths;
     - the **residual hash**: `compute_row_hash` over the row as it is after the scrub;
     - the reason.

     It never records the value.
   - **What `verify_chain` checks.** A row whose content no longer recomputes to its
     `row_hash` is not a break if two things hold:
     1. the latest `audit_event.scrub` event naming that row records the same `row_hash`;
     2. the row's current content recomputes to that event's residual hash.

     The links (`prev_hash`) and every anchored head are untouched, because `row_hash` is
     unchanged. A scrubbed row counts as verified and is also reported in a new
     `scrubbed_count`, so an operator can see how many rows rely on a scrub record rather than
     their own hash. Anything else is still a break, including a column changed beside the
     scrubbed path.
5. **Each scrub is published to the anchor, which closes the gap a scrub record opens.**
   - **The gap.** A scrubbed row is vouched for by its scrub event, not its original hash.
     An actor with direct database write access, the §9 threat model, could edit any field of
     an anchored row and append a forged `audit_event.scrub` event whose residual matches
     the edit.
     The chain alone cannot tell that from a real scrub.
   - **The receipt.** Each scrub therefore publishes a receipt through the `TamperAnchor`
     seam after it commits: target id, original `row_hash`, residual hash, scrub event id.
     It uses a new `publish_scrub` method beside `publish`, because a head's payload has no
     place for a target id. A forged scrub event has no receipt, because the receipt
     lives under different control than the database.
   - **`object_lock`.** `verify_anchors` reads receipts back, from a prefix beside the heads'
     (`<prefix>-scrubs/`) so a head listing never reads one. A scrub event with no receipt is
     an `unanchored_scrub` and makes the status `mismatch`; the daily `verify_audit_chain` task
     logs it at ERROR. A receipt counts only if its target and both hashes equal the scrub
     event's, so a residual edited after its receipt was published does not pass on the id.
     Which scrubs are judged is decided by **chain position**, never by `occurred_at`, which
     whoever writes the row sets: every verified scrub chained after the oldest published head,
     or at or after the oldest scrub with any receipt. An older scrub predates the anchor. When
     more receipts exist than one read returns, only scrubs at or after the oldest receipt read
     are judged, and the result says `truncated`. A receipt with no scrub event, or an object the app did not write, is an `orphan_receipt`:
     reported, not a mismatch.
   - **`webhook`.** The sink holds the receipts for an auditor; DataQ cannot read them back,
     the same as for heads.
   - **`none`.** A scrub is exactly as trustworthy as the database, the posture §9 already
     states for an unanchored chain.
   - **A publish failure never blocks the scrub.** It is logged at ERROR. Erasing a value
     that should not be held is the obligation, the same trade retention makes.
6. **The privilege is granted per transaction, not permanently.** The scrub runs
   `GRANT UPDATE (before, after, scrubbed_at) ON audit_events TO CURRENT_USER`, the UPDATE,
   then the REVOKE, all in one transaction, mirroring retention's DELETE. A stray ORM update
   to a payload still fails at any other moment. This is a guard against accident, not
   against the owner, for the reasons decision 7 already records.
7. **Retention.** A scrub event is always newer than the row it names, so retention purges
   the target first, and a purged scrub event can never leave a live scrubbed row unexplained.
   Its receipt outlives it in the store, so a receipt older than the latest legitimate purge
   cutoff is counted as purged, not as an orphan: the rule the head read-back already applies,
   with the same guard against a forged far-future checkpoint.

**Alternatives considered.**
- **A commitment hash scheme for new rows.** Each scrubbable value would be hashed as a
  salted digest, so a scrub deletes the value and its salt and verification stays
  self-contained. Rejected: it does not help any existing row, which is the backlog this
  exists for, and it leaves two hash schemes to verify forever. The residual hash plus
  receipt covers old and new rows the same way.
- **Re-hashing the chain forward from the scrubbed row.** Rejected: it invalidates every
  anchored head after it, which is exactly the signature of the tamper the anchor exists to
  catch.

**Out of scope.** G2's payload erasure. `actor_label` is unhashed and is pseudonymized in
place by its own path (decision 6.5). A future erasure of payload PII would add paths to the
allow-list in 1 through its own amendment, reusing this mechanism.
