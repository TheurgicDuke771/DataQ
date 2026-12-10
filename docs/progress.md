# DataQ — progress tracker (v1.5)

The live task tracker for the current cycle, updated by every PR that implements a tracked
item (the PR template has a checkbox for it). GitHub milestones are the source of truth for
status; this file is the readable plan. CLAUDE.md §13 carries only the headline.

Earlier cycles: the release tags `v1.0.0` (2026-07-04), `v1.1.0` (2026-08-21), `v1.2.0`
(2026-10-04), `v1.3.0` (2026-11-28) and `v1.4.0` (2026-12-09), and the
[changelog](site/reference/changelog.md). Their ledgers and retrospectives are in git
history: v1.4's (Week 0 to the retro) is the last version of this file before 2026-12-11.

| Symbol | Meaning |
|---|---|
| ✅ | Done — PR merged to `main` |
| 🟡 | In progress — open PR or partly shipped |
| ⬜ | Not started |
| ➡️ | Rolled to another milestone, with the reason |

## Snapshot

| | |
|---|---|
| **Cycle** | v1.5 — research, then build, 2027-01-04 → 2027-02-27 ([context/roadmap-v1.5.md](../context/roadmap-v1.5.md)). **Week 5 pulled forward on 2026-12-10** (owner): its no-cloud build items started before kickoff. The GCP window and the W1–W2 research decisions are unchanged. |
| **Environment** | No cloud deployment of our own (the test estate was retired 2026-10-03). Live lanes: a BigQuery **sandbox** project (no billing; tables expire after 60 days) and a Databricks **Free Edition** workspace, which refused to start its warehouse on 2026-12-10 (`INACTIVE`) until the owner signs in again. Snowflake, Azure and AWS still wait on [#2224](https://github.com/TheurgicDuke771/DataQ/issues/2224). |
| **Open issues** | 37 (2026-12-11): Week 5: 7 · v1.5: 21 · Parked (blocked on cloud infrastructure): 9. |

## Before kickoff (2026-12-10)

Work merged into v1.5 ahead of the cycle, outside a weekly milestone.

| | Item | PR |
|---|---|---|
| ✅ | A schedule skips its tick while the suite has a run queued or running; reproduced first, race-safe across dispatchers ([#2643](https://github.com/TheurgicDuke771/DataQ/issues/2643), resilience epic [#2636](https://github.com/TheurgicDuke771/DataQ/issues/2636)) | [#2953](https://github.com/TheurgicDuke771/DataQ/pull/2953) |

Filed: [#2954](https://github.com/TheurgicDuke771/DataQ/issues/2954) (show a skipped tick on the schedule), [#2955](https://github.com/TheurgicDuke771/DataQ/issues/2955) (a date-like
string in a distinct-values set errors the check on a text column), [#2964](https://github.com/TheurgicDuke771/DataQ/issues/2964) (adding a second dbt connection to an env silently stops bindings on unlisted jobs), [#2965](https://github.com/TheurgicDuke771/DataQ/issues/2965) (lineage health names dbt instead of asking the provider).

## Week 5 — Iceberg frame lane, dbt connections, results UX & correctness debt

Milestone `v1.5 Week 5 — …` (due 2027-02-06), started 2026-12-10. No GCP this week.

| | Item | PR |
|---|---|---|
| ✅ | Iceberg: a width-aware frame-bytes cap before the read ([#2949](https://github.com/TheurgicDuke771/DataQ/issues/2949)) | [#2957](https://github.com/TheurgicDuke771/DataQ/pull/2957) |
| ✅ | Iceberg: the admission estimate also samples the files the column bounds point at ([#2820](https://github.com/TheurgicDuke771/DataQ/issues/2820)) | [#2959](https://github.com/TheurgicDuke771/DataQ/pull/2959) |
| 🟡 | Iceberg: head and random sampling through the Arrow batch reader ([#2817](https://github.com/TheurgicDuke771/DataQ/issues/2817)) | [#2963](https://github.com/TheurgicDuke771/DataQ/pull/2963) |
| ✅ | Several dbt connections per env, one per project ([#2860](https://github.com/TheurgicDuke771/DataQ/issues/2860)) | [#2960](https://github.com/TheurgicDuke771/DataQ/pull/2960) |
| 🟡 | Detected seasonal periods for whole-table yearly anomaly checks ([#2490](https://github.com/TheurgicDuke771/DataQ/issues/2490)) | [#2956](https://github.com/TheurgicDuke771/DataQ/pull/2956) |
| 🟡 | The yearly comparison explained on whole-table anomaly checks ([#2498](https://github.com/TheurgicDuke771/DataQ/issues/2498)) | [#2961](https://github.com/TheurgicDuke771/DataQ/pull/2961) |
| ⬜ | A full run picker for "Compare with…" ([#2528](https://github.com/TheurgicDuke771/DataQ/issues/2528)) | — |
| 🟡 | Flat-file range reads pinned to one object version ([#2946](https://github.com/TheurgicDuke771/DataQ/issues/2946)) | [#2966](https://github.com/TheurgicDuke771/DataQ/pull/2966) |
| ✅ | `contain_set` fetches only the expected set on SQL lanes: +624 MiB → 0 on 2M distinct values; live-matched on BigQuery, MariaDB, Trino ([#2819](https://github.com/TheurgicDuke771/DataQ/issues/2819)) | [#2958](https://github.com/TheurgicDuke771/DataQ/pull/2958) |
| 🟡 | Audit-chain verify without an in-memory link map ([#2821](https://github.com/TheurgicDuke771/DataQ/issues/2821)) | — |

## Updating this file

When a PR merges: flip the row it implements (`⬜` → `✅`, or `🟡` if partial) and append
`— [PR #N](https://github.com/TheurgicDuke771/DataQ/pull/N)`; refresh the Snapshot counts;
strike through a carried-over item it closes. Work outside the plan gets its own row with a
note.
