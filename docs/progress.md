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
| **Cycle** | v1.5 — research, then build, 2027-01-04 → 2027-02-27 ([context/roadmap-v1.5.md](../context/roadmap-v1.5.md)). **Week 5 pulled forward on 2026-12-10** (owner): its no-cloud build items started before kickoff. **The whole cycle started on 2026-12-11** (owner): the per-week milestones are cut with the roadmap's due dates and the work runs ahead of them. The GCP window stays parked with the cloud credits. |
| **Environment** | No cloud deployment of our own (the test estate was retired 2026-10-03). Live lanes: a BigQuery **sandbox** project (no billing; tables expire after 60 days) and a Databricks **Free Edition** workspace (warehouse stopped by default; it refused to start on 2026-12-10 until the owner signed in again, and has started since 2026-12-11). Snowflake, Azure and AWS still wait on [#2224](https://github.com/TheurgicDuke771/DataQ/issues/2224). |
| **Open issues** | 14 (2026-12-22): the weekly milestones: 0 · v1.5: 3 (the unscheduled #717, #1689, #1690) · Parked (blocked on cloud infrastructure): 11. |

## Before kickoff (2026-12-10)

Work merged into v1.5 ahead of the cycle, outside a weekly milestone.

| | Item | PR |
|---|---|---|
| ✅ | A schedule skips its tick while the suite has a run queued or running; reproduced first, race-safe across dispatchers ([#2643](https://github.com/TheurgicDuke771/DataQ/issues/2643), resilience epic [#2636](https://github.com/TheurgicDuke771/DataQ/issues/2636)) | [#2953](https://github.com/TheurgicDuke771/DataQ/pull/2953) |

Filed: [#2954](https://github.com/TheurgicDuke771/DataQ/issues/2954) (show a skipped tick on the schedule), [#2955](https://github.com/TheurgicDuke771/DataQ/issues/2955) (a date-like
string in a distinct-values set errors the check on a text column).

## Weeks 1–2 — research and decisions

Milestone `v1.5 Weeks 1–2 — research and decisions` (due 2027-01-16), started 2026-12-11. Research
memos and the decisions table: [context/research-v1.5.md](../context/research-v1.5.md).

| | Item | PR |
|---|---|---|
| ✅ | Research memos: feature shortlist, conda → uv, OpenLineage receiver, cloud access (parked) | [#2977](https://github.com/TheurgicDuke771/DataQ/pull/2977) |
| ✅ | Features chosen (owner, 2026-12-11): incident ownership ([#2978](https://github.com/TheurgicDuke771/DataQ/issues/2978)) and dbt test results import ([#2979](https://github.com/TheurgicDuke771/DataQ/issues/2979)), each with an ADR first | — |
| ✅ | OpenLineage: no receiver; enrich the emitted facets ([#2980](https://github.com/TheurgicDuke771/DataQ/issues/2980)): each check's status, name and measurement, null and row counts | [#3069](https://github.com/TheurgicDuke771/DataQ/pull/3069) |
| ✅ | conda → uv: the full move (owner, 2026-12-11), ADR 0054 and its rollout: the project and lock, CI, the image (same package set, less pip), the local env with its docs (conda and the requirement files removed), and Dependabot's `uv` ecosystem after a trial ([#2523](https://github.com/TheurgicDuke771/DataQ/issues/2523)) | [#2981](https://github.com/TheurgicDuke771/DataQ/pull/2981), [#2987](https://github.com/TheurgicDuke771/DataQ/pull/2987), [#2988](https://github.com/TheurgicDuke771/DataQ/pull/2988), [#2989](https://github.com/TheurgicDuke771/DataQ/pull/2989), [#2990](https://github.com/TheurgicDuke771/DataQ/pull/2990), [#2992](https://github.com/TheurgicDuke771/DataQ/pull/2992), [#3018](https://github.com/TheurgicDuke771/DataQ/pull/3018) |

## Weeks 3–4 — resilience epic [#2636](https://github.com/TheurgicDuke771/DataQ/issues/2636)

Milestone `v1.5 Weeks 3–4 — resilience epic #2636` (due 2027-01-30), started 2026-12-11,
**closed 2026-12-12** with the epic. [#2641](https://github.com/TheurgicDuke771/DataQ/issues/2641)
(production-posture switches for the reference stacks) and [#3022](https://github.com/TheurgicDuke771/DataQ/issues/3022)
(their metrics pipeline) stay parked until a cloud window.

| | Item | PR |
|---|---|---|
| ✅ | A run lost with the broker fails after 30 minutes, not an hour, with an honest reason; a late delivery of a failed run does nothing ([#2638](https://github.com/TheurgicDuke771/DataQ/issues/2638)) | [#2976](https://github.com/TheurgicDuke771/DataQ/pull/2976) |
| ✅ | Each destination's delivery outcome is recorded, a failed delivery no longer counts as alerted (a repeat retries only what failed), and the last delivery shows on channels, admin health, the API and MCP ([#2639](https://github.com/TheurgicDuke771/DataQ/issues/2639)) | [#2983](https://github.com/TheurgicDuke771/DataQ/pull/2983), [#2986](https://github.com/TheurgicDuke771/DataQ/pull/2986) |
| ✅ | DR and production-readiness guide: a failure matrix, what each store loses, three recovery tiers and a restore drill ([#2637](https://github.com/TheurgicDuke771/DataQ/issues/2637)) | [#3020](https://github.com/TheurgicDuke771/DataQ/pull/3020) |
| ✅ | `/readyz` reports the broker's state from a background probe, without gating readiness ([#2644](https://github.com/TheurgicDuke771/DataQ/issues/2644)) | [#2993](https://github.com/TheurgicDuke771/DataQ/pull/2993) |
| ✅ | Scheduled-backup and restore scripts for the prebuilt-image stack ([#2642](https://github.com/TheurgicDuke771/DataQ/issues/2642)) | [#3019](https://github.com/TheurgicDuke771/DataQ/pull/3019) |
| ✅ | Platform metrics over OTLP with no scrape endpoint (ADR 0055): seven metrics on queue, runs, beat, broker and failures, off by default ([#2640](https://github.com/TheurgicDuke771/DataQ/issues/2640)) | [#3021](https://github.com/TheurgicDuke771/DataQ/pull/3021), [#3023](https://github.com/TheurgicDuke771/DataQ/pull/3023) |
| ✅ | One in-run retry for an alert delivery that provably reached nothing, under one deadline per alert ([#2984](https://github.com/TheurgicDuke771/DataQ/issues/2984)) | [#3024](https://github.com/TheurgicDuke771/DataQ/pull/3024) |
| ✅ | A suite's own failed Teams, Slack or email delivery on its Notifications panel and REST read ([#2985](https://github.com/TheurgicDuke771/DataQ/issues/2985)) | [#3027](https://github.com/TheurgicDuke771/DataQ/pull/3027) |
| ✅ | Usage telemetry: a forked worker child builds its own providers and never re-exports its parent's counts; each process carries its own `service.instance.id` ([#3025](https://github.com/TheurgicDuke771/DataQ/issues/3025)) | [#3031](https://github.com/TheurgicDuke771/DataQ/pull/3031) |
| ✅ | A webhook host that does not resolve reads *unreachable* (not blocked) and gets the in-run retry; it is never sent to ([#3026](https://github.com/TheurgicDuke771/DataQ/issues/3026)) | [#3032](https://github.com/TheurgicDuke771/DataQ/pull/3032) |

Filed: [#2984](https://github.com/TheurgicDuke771/DataQ/issues/2984) and [#2985](https://github.com/TheurgicDuke771/DataQ/issues/2985) (both done above), [#3022](https://github.com/TheurgicDuke771/DataQ/issues/3022) (the OpenTofu stacks need a metrics pipeline; parked), [#3025](https://github.com/TheurgicDuke771/DataQ/issues/3025) and [#3026](https://github.com/TheurgicDuke771/DataQ/issues/3026) (both done above).

## Weeks 5–7 — chosen features

Milestone `v1.5 Weeks 5–7 — chosen features` (due 2027-02-20).

| | Item | PR |
|---|---|---|
| ✅ | Incident ownership: assignee, asset owners, owner-aware routing — ADR 0056 accepted 2026-12-12, built and documented ([#2978](https://github.com/TheurgicDuke771/DataQ/issues/2978)) | [#3028](https://github.com/TheurgicDuke771/DataQ/pull/3028) (ADR), [#3035](https://github.com/TheurgicDuke771/DataQ/pull/3035), [#3036](https://github.com/TheurgicDuke771/DataQ/pull/3036), [#3037](https://github.com/TheurgicDuke771/DataQ/pull/3037), [#3038](https://github.com/TheurgicDuke771/DataQ/pull/3038), [#3039](https://github.com/TheurgicDuke771/DataQ/pull/3039), [#3040](https://github.com/TheurgicDuke771/DataQ/pull/3040), [#3041](https://github.com/TheurgicDuke771/DataQ/pull/3041), [#3042](https://github.com/TheurgicDuke771/DataQ/pull/3042), [#3043](https://github.com/TheurgicDuke771/DataQ/pull/3043), [#3045](https://github.com/TheurgicDuke771/DataQ/pull/3045) |
| ✅ | dbt test results as first-class DQ signals — ADR 0057 accepted 2026-12-12 (amends 0029 and 0034), built and documented ([#2979](https://github.com/TheurgicDuke771/DataQ/issues/2979)); follow-up [#3055](https://github.com/TheurgicDuke771/DataQ/issues/3055) | [#3029](https://github.com/TheurgicDuke771/DataQ/pull/3029) (ADR), [#3044](https://github.com/TheurgicDuke771/DataQ/pull/3044), [#3046](https://github.com/TheurgicDuke771/DataQ/pull/3046), [#3049](https://github.com/TheurgicDuke771/DataQ/pull/3049), [#3050](https://github.com/TheurgicDuke771/DataQ/pull/3050), [#3053](https://github.com/TheurgicDuke771/DataQ/pull/3053), [#3054](https://github.com/TheurgicDuke771/DataQ/pull/3054), [#3056](https://github.com/TheurgicDuke771/DataQ/pull/3056), [#3057](https://github.com/TheurgicDuke771/DataQ/pull/3057), [#3058](https://github.com/TheurgicDuke771/DataQ/pull/3058) |

## Week 5 — Iceberg frame lane, dbt connections, results UX & correctness debt

Milestone `v1.5 Week 5 — …` (due 2027-02-06), started 2026-12-10. No GCP this week.

| | Item | PR |
|---|---|---|
| ✅ | Iceberg: a width-aware frame-bytes cap before the read ([#2949](https://github.com/TheurgicDuke771/DataQ/issues/2949)) | [#2957](https://github.com/TheurgicDuke771/DataQ/pull/2957) |
| ✅ | Iceberg: the admission estimate also samples the files the column bounds point at ([#2820](https://github.com/TheurgicDuke771/DataQ/issues/2820)) | [#2959](https://github.com/TheurgicDuke771/DataQ/pull/2959) |
| ✅ | Iceberg: head and random sampling through the Arrow batch reader ([#2817](https://github.com/TheurgicDuke771/DataQ/issues/2817)) | [#2963](https://github.com/TheurgicDuke771/DataQ/pull/2963) |
| ✅ | Several dbt connections per env, one per project ([#2860](https://github.com/TheurgicDuke771/DataQ/issues/2860)) | [#2960](https://github.com/TheurgicDuke771/DataQ/pull/2960) |
| ✅ | Detected seasonal periods for whole-table yearly anomaly checks ([#2490](https://github.com/TheurgicDuke771/DataQ/issues/2490)) | [#2956](https://github.com/TheurgicDuke771/DataQ/pull/2956) |
| ✅ | The yearly comparison explained on whole-table anomaly checks ([#2498](https://github.com/TheurgicDuke771/DataQ/issues/2498)) | [#2961](https://github.com/TheurgicDuke771/DataQ/pull/2961) |
| ✅ | A full run picker for "Compare with…" ([#2528](https://github.com/TheurgicDuke771/DataQ/issues/2528)) | [#2973](https://github.com/TheurgicDuke771/DataQ/pull/2973) |
| ✅ | Flat-file range reads pinned to one object version ([#2946](https://github.com/TheurgicDuke771/DataQ/issues/2946)) | [#2966](https://github.com/TheurgicDuke771/DataQ/pull/2966) |
| ✅ | `contain_set` fetches only the expected set on SQL lanes: +624 MiB → 0 on 2M distinct values; live-matched on BigQuery, MariaDB, Trino and Unity Catalog ([#2819](https://github.com/TheurgicDuke771/DataQ/issues/2819)) | [#2958](https://github.com/TheurgicDuke771/DataQ/pull/2958) |
| ✅ | Audit-chain verify without an in-memory link map ([#2821](https://github.com/TheurgicDuke771/DataQ/issues/2821)) | [#2972](https://github.com/TheurgicDuke771/DataQ/pull/2972) |

Outside the plan, Week 5:

| | Item | PR |
|---|---|---|
| ✅ | The dependency audit accepts four `orjson` advisories that have no fixed release, by ID and on owner decision; superseded 2026-12-13: `orjson` is excluded from the lock, so nothing is ignored ([#2970](https://github.com/TheurgicDuke771/DataQ/issues/2970)) | [#2971](https://github.com/TheurgicDuke771/DataQ/pull/2971), [#3060](https://github.com/TheurgicDuke771/DataQ/pull/3060) |
| ✅ | The pre-commit mypy hook also type-checks `backend/tests`, as CI does ([#2967](https://github.com/TheurgicDuke771/DataQ/issues/2967)) | [#2968](https://github.com/TheurgicDuke771/DataQ/pull/2968) |
| ✅ | A dbt connection create, `jobs` edit or delete is refused when it would stop an enabled trigger binding firing ([#2964](https://github.com/TheurgicDuke771/DataQ/issues/2964), filed in Week 5) | [#2975](https://github.com/TheurgicDuke771/DataQ/pull/2975) |

Filed: [#2964](https://github.com/TheurgicDuke771/DataQ/issues/2964) (a second dbt connection in an env silently stops bindings on unlisted jobs), [#2965](https://github.com/TheurgicDuke771/DataQ/issues/2965) (lineage health names dbt instead of asking the provider), [#2969](https://github.com/TheurgicDuke771/DataQ/issues/2969) (hashed audit rows the chain walk never reaches are not reported).

## v1.5 — locally buildable issues (2026-12-13 → 12-15)

Milestone `v1.5 — research, then build`: the issues that need no cloud, one PR each.

| | Item | PR |
|---|---|---|
| ✅ | Playwright 1.66, and the trend drawer's axe scan runs on Firefox again ([#2759](https://github.com/TheurgicDuke771/DataQ/issues/2759)) | [#3063](https://github.com/TheurgicDuke771/DataQ/pull/3063) |
| ✅ | Lineage health asks the provider registry which providers feed lineage ([#2965](https://github.com/TheurgicDuke771/DataQ/issues/2965)) | [#3062](https://github.com/TheurgicDuke771/DataQ/pull/3062) |
| ✅ | A schedule shows its last skipped tick and why ([#2954](https://github.com/TheurgicDuke771/DataQ/issues/2954)) | [#3064](https://github.com/TheurgicDuke771/DataQ/pull/3064) |
| ✅ | The SQL Server live lane runs against a local Babelfish for PostgreSQL ([#2312](https://github.com/TheurgicDuke771/DataQ/issues/2312)) | [#3067](https://github.com/TheurgicDuke771/DataQ/pull/3067) |
| ✅ | cryptography 51.0.1 and msal 1.40.0; a malformed certificate name is a mismatch, not an error ([#2907](https://github.com/TheurgicDuke771/DataQ/issues/2907)) | [#3068](https://github.com/TheurgicDuke771/DataQ/pull/3068) |
| ✅ | A retention purge records the chain link it cuts, so a healthy chain no longer reads as broken after it ([#3070](https://github.com/TheurgicDuke771/DataQ/issues/3070), P1, found here) | [#3071](https://github.com/TheurgicDuke771/DataQ/pull/3071) |
| ✅ | Audit verification reports hashed events the chain walk never reaches, as `broken` ([#2969](https://github.com/TheurgicDuke771/DataQ/issues/2969)) | [#3082](https://github.com/TheurgicDuke771/DataQ/pull/3082) |
| ✅ | A failing check on a frame costs the memory of a passing one: at the scan cap 1,960 → 1,151 MiB on Parquet, and no longer killed with an identifier column ([#2818](https://github.com/TheurgicDuke771/DataQ/issues/2818)) | [#3086](https://github.com/TheurgicDuke771/DataQ/pull/3086) |

Outside the plan:

| | Item | PR |
|---|---|---|
| ✅ | A column profile on `mssql` resolves names case-insensitively, like SQL Server ([#3065](https://github.com/TheurgicDuke771/DataQ/issues/3065), found by the Babelfish lane) | [#3066](https://github.com/TheurgicDuke771/DataQ/pull/3066) |
| ✅ | Pair and multicolumn-sum checks no longer error on Arrow-typed frames with nulls (Parquet, JSON, Iceberg, the UC frame) ([#3084](https://github.com/TheurgicDuke771/DataQ/issues/3084), found here) | [#3091](https://github.com/TheurgicDuke771/DataQ/pull/3091) |
| ✅ | `between` on an Arrow numeric column compares in one vectorized pass: 25 checks on 6M Parquet rows 9.3 → 1.1 s ([#3085](https://github.com/TheurgicDuke771/DataQ/issues/3085), found here) | [#3092](https://github.com/TheurgicDuke771/DataQ/pull/3092) |
| ✅ | An unhashed audit event dated after the chain started is reported as `broken`, not counted as history ([#3083](https://github.com/TheurgicDuke771/DataQ/issues/3083), found here) | [#3093](https://github.com/TheurgicDuke771/DataQ/pull/3093) |
| ✅ | The schedules table fits its panel again: a skipped tick is a note under *Last run*, not its own column ([#3094](https://github.com/TheurgicDuke771/DataQ/issues/3094), found here) | [#3095](https://github.com/TheurgicDuke771/DataQ/pull/3095) |
| ✅ | Ten Dependabot bumps, checked together locally; `databricks-sql-connector` 4.11.0 live-matched against 4.10.0 on the Free Edition workspace | [#3072](https://github.com/TheurgicDuke771/DataQ/pull/3072), [#3073](https://github.com/TheurgicDuke771/DataQ/pull/3073), [#3075](https://github.com/TheurgicDuke771/DataQ/pull/3075), [#3077](https://github.com/TheurgicDuke771/DataQ/pull/3077), [#3078](https://github.com/TheurgicDuke771/DataQ/pull/3078), [#3079](https://github.com/TheurgicDuke771/DataQ/pull/3079), [#3081](https://github.com/TheurgicDuke771/DataQ/pull/3081), [#3087](https://github.com/TheurgicDuke771/DataQ/pull/3087), [#3088](https://github.com/TheurgicDuke771/DataQ/pull/3088), [#3089](https://github.com/TheurgicDuke771/DataQ/pull/3089) |

## v1.5 — real-world test campaign (2026-12-17 → 12-18)

Milestone `v1.5 — research, then build`. ETL/ELT scenarios run end to end against the
contributor stack, the prebuilt-image stack, the local emulators and the live lanes: retail
loads through Airflow, dbt and the flat-file stores, outages of the broker, database and
secret store, an upgrade from `v1.4.0` with a rollback, and scale (5M rows pushed down,
a file over the scan cap, a 24-run burst). Live lanes on `main`: GCS emulator, Babelfish
(`mssql`), Trino, the BigQuery emulator and sandbox, and Unity Catalog on the Free Edition
workspace. Every finding was fixed in its own PR or filed.

| | Item | PR |
|---|---|---|
| ✅ | Real-commit tests name their scratch databases and roles per xdist worker, so `pytest -n` no longer collides ([#3096](https://github.com/TheurgicDuke771/DataQ/issues/3096)) | [#3099](https://github.com/TheurgicDuke771/DataQ/pull/3099) |
| ✅ | `get_pipeline_status` says why a pipeline run failed, so *why did pipeline Y fail* has an answer ([#3101](https://github.com/TheurgicDuke771/DataQ/issues/3101)) | [#3105](https://github.com/TheurgicDuke771/DataQ/pull/3105) |
| ✅ | A failed run of a bound pipeline alerts the workspace channels within a second, once per outage; a cancelled run neither raises nor clears it ([#3097](https://github.com/TheurgicDuke771/DataQ/issues/3097)) | [#3108](https://github.com/TheurgicDuke771/DataQ/pull/3108) |
| ✅ | Unity Catalog: every workspace connect is bounded to 10 minutes per request, and a host that does not resolve fails at once with a reason ([#3103](https://github.com/TheurgicDuke771/DataQ/issues/3103)) | [#3109](https://github.com/TheurgicDuke771/DataQ/pull/3109) |
| ✅ | Comparison: the schema diff lists only one-sided columns, and columns on both sides that were not compared are their own field ([#3100](https://github.com/TheurgicDuke771/DataQ/issues/3100)) | [#3110](https://github.com/TheurgicDuke771/DataQ/pull/3110) |
| ✅ | The advisory-lock test counts its own backend's lock, not the cluster's ([#3111](https://github.com/TheurgicDuke771/DataQ/issues/3111), found here) | [#3112](https://github.com/TheurgicDuke771/DataQ/pull/3112) |
| ✅ | A missing stored credential reads as missing, with what to do, on every door: runs, browse, profile, comparison (naming the side), inventory sync and orchestration polls ([#3098](https://github.com/TheurgicDuke771/DataQ/issues/3098)) | [#3113](https://github.com/TheurgicDuke771/DataQ/pull/3113) |
| ✅ | The dbt test-results import's changelog entry says how to roll it back | [#3114](https://github.com/TheurgicDuke771/DataQ/pull/3114) |
| ✅ | The new-check and new-connection picker tiles are keyboard buttons named by their visible text, and a pick moves focus to the next step ([#3116](https://github.com/TheurgicDuke771/DataQ/issues/3116), from the UI pass) | [#3125](https://github.com/TheurgicDuke771/DataQ/pull/3125) |
| ✅ | **Test** and the edit re-test name a missing credential and its fix ([#3124](https://github.com/TheurgicDuke771/DataQ/issues/3124), found verifying [#3113](https://github.com/TheurgicDuke771/DataQ/pull/3113) live) | [#3126](https://github.com/TheurgicDuke771/DataQ/pull/3126) |
| ✅ | An expanded comparison row no longer widens Run detail to ~500,000 px: the expanded row is sized by the table's columns (`contain: inline-size`), on the run comparison too ([#3115](https://github.com/TheurgicDuke771/DataQ/issues/3115), from the UI pass) | [#3127](https://github.com/TheurgicDuke771/DataQ/pull/3127) |
| ✅ | The header account menu is a keyboard button, so Sign out is reachable without a mouse ([#3128](https://github.com/TheurgicDuke771/DataQ/issues/3128), found checking [#3116](https://github.com/TheurgicDuke771/DataQ/issues/3116)) | [#3129](https://github.com/TheurgicDuke771/DataQ/pull/3129) |
| ✅ | The header shows the avatar alone below 768 px, its name kept for screen readers ([#3117](https://github.com/TheurgicDuke771/DataQ/issues/3117)) | [#3130](https://github.com/TheurgicDuke771/DataQ/pull/3130) |
| ✅ | Panel subtitles wrap instead of clipping at phone widths, through one shared panel title; the first phone-width layout e2e ([#3118](https://github.com/TheurgicDuke771/DataQ/issues/3118)) | [#3131](https://github.com/TheurgicDuke771/DataQ/pull/3131) |
| ✅ | A selected suite shows alone below 768 px, under an *All suites* link, without remounting across the breakpoint ([#3119](https://github.com/TheurgicDuke771/DataQ/issues/3119)) | [#3132](https://github.com/TheurgicDuke771/DataQ/pull/3132) |
| ✅ | A comparison's Reconciliation panel lists its schema diff: compared, one-sided and not-compared columns ([#3121](https://github.com/TheurgicDuke771/DataQ/issues/3121)) | [#3133](https://github.com/TheurgicDuke771/DataQ/pull/3133) |
| ✅ | The pipeline-runs *Failure reason* sits next to *Status* (part of [#3120](https://github.com/TheurgicDuke771/DataQ/issues/3120)) | [#3134](https://github.com/TheurgicDuke771/DataQ/pull/3134) |
| ✅ | The inventory sweep's broken-connection test commits its setup and runs both orders; it flaked when the broken connection came first ([#3135](https://github.com/TheurgicDuke771/DataQ/issues/3135), found in CI here) | [#3136](https://github.com/TheurgicDuke771/DataQ/pull/3136) |
| ✅ | A dialog opened from a menu returns focus to the menu's button; every menu goes through a shared `Dropdown` (part of [#3120](https://github.com/TheurgicDuke771/DataQ/issues/3120)) | [#3138](https://github.com/TheurgicDuke771/DataQ/pull/3138) |
| ✅ | Position-only table rows are keyed without antd's deprecated index argument, at four tables, with an ESLint rule against it (part of [#3120](https://github.com/TheurgicDuke771/DataQ/issues/3120)) | [#3139](https://github.com/TheurgicDuke771/DataQ/pull/3139) |
| ✅ | A schedule's *Status* switch stays in view at phone widths: *Status* and Remove are pinned right (part of [#3120](https://github.com/TheurgicDuke771/DataQ/issues/3120)) | [#3140](https://github.com/TheurgicDuke771/DataQ/pull/3140) |
| ✅ | The Triggers panel suggests the pipeline ids DataQ has seen run, per provider and env (part of [#3122](https://github.com/TheurgicDuke771/DataQ/issues/3122)) | [#3141](https://github.com/TheurgicDuke771/DataQ/pull/3141) |
| ✅ | The freshness check editor shows the bound pipeline's cadence and offers its fail threshold ([#3122](https://github.com/TheurgicDuke771/DataQ/issues/3122)) | [#3142](https://github.com/TheurgicDuke771/DataQ/pull/3142) |
| ✅ | Four routes no longer overflow `main` sideways at 390 px; a wide allowlist or contract table scrolls inside its card ([#3143](https://github.com/TheurgicDuke771/DataQ/issues/3143)) | [#3144](https://github.com/TheurgicDuke771/DataQ/pull/3144) |
| ✅ | A phone-width Playwright project (Pixel 7) runs the layout spec and the axe scan on every PR ([#3123](https://github.com/TheurgicDuke771/DataQ/issues/3123)) | [#3145](https://github.com/TheurgicDuke771/DataQ/pull/3145) |

Built after the owner's decisions (2026-12-19), each recorded on its issue:

| | Item | PR |
|---|---|---|
| ✅ | A uniqueness check on the generic SQL engines is counted in one `GROUP BY`, not GX's per-row `NOT IN` (live: 10 s → 6 ms on Postgres) ([#3106](https://github.com/TheurgicDuke771/DataQ/issues/3106)) | [#3146](https://github.com/TheurgicDuke771/DataQ/pull/3146) |
| ✅ | Cancelling a running run cancels its query in flight within about two seconds; SQL Server gets only the attention signal (live on PostgreSQL, MariaDB and Babelfish) ([#3107](https://github.com/TheurgicDuke771/DataQ/issues/3107)) | [#3148](https://github.com/TheurgicDuke771/DataQ/pull/3148) |
| ✅ | The prebuilt-image stack seeds only the operator's sign-in, and never touches an existing user ([#3104](https://github.com/TheurgicDuke771/DataQ/issues/3104)) | [#3149](https://github.com/TheurgicDuke771/DataQ/pull/3149) |
| ✅ | Anomaly checks on counts, sums and freshness have a spread floor (0.2% of the mean, 15 minutes) with a per-check override ([#3102](https://github.com/TheurgicDuke771/DataQ/issues/3102)) | [#3150](https://github.com/TheurgicDuke771/DataQ/pull/3150) |
| ✅ | The pinned client generator runs in its own uvx environment with the locked ruff ([#2941](https://github.com/TheurgicDuke771/DataQ/issues/2941)) | [#3152](https://github.com/TheurgicDuke771/DataQ/pull/3152) |

Filed from those reviews, and built on 2026-12-20:

| | Item | PR |
|---|---|---|
| ✅ | The MySQL lane names its servers by host and port, and URL credentials are masked in every generated test ID ([#3147](https://github.com/TheurgicDuke771/DataQ/issues/3147)) | [#3157](https://github.com/TheurgicDuke771/DataQ/pull/3157) |
| ✅ | An aggregate bound past float range, or a volume bound of `1e400`, is a 422, not a 500 ([#3151](https://github.com/TheurgicDuke771/DataQ/issues/3151)) | [#3156](https://github.com/TheurgicDuke771/DataQ/pull/3156) |
| ✅ | The client generator's dependencies resolve as of one fixed date (owner's choice), and the audit covers those exact releases ([#3153](https://github.com/TheurgicDuke771/DataQ/issues/3153)) | [#3158](https://github.com/TheurgicDuke771/DataQ/pull/3158) |
| ✅ | `NaN`, an infinite number or an unpaired surrogate in a request is a 422 naming the field, on REST, the YAML import and MCP, and an error reply is always encodable ([#3155](https://github.com/TheurgicDuke771/DataQ/issues/3155), found fixing #3151) | [#3161](https://github.com/TheurgicDuke771/DataQ/pull/3161) |
| ✅ | A failed pipeline run is recorded whatever its error text holds; an event whose ids cannot be stored is a 422 naming the field, and a poll skips only that run ([#3160](https://github.com/TheurgicDuke771/DataQ/issues/3160), found fixing #3155) | [#3163](https://github.com/TheurgicDuke771/DataQ/pull/3163) |
| ✅ | A long pipeline name with its run id starts its bound suites: `runs.triggered_by` widened to 576, the widest every accepted value still fits its indexes; the upgrade rebuilds two indexes under a lock of about 1.5 s per million runs, accepted by the owner ([#3164](https://github.com/TheurgicDuke771/DataQ/issues/3164), found reviewing #3160) | [#3166](https://github.com/TheurgicDuke771/DataQ/pull/3166) |

Nothing new filed. [#3120](https://github.com/TheurgicDuke771/DataQ/issues/3120) closed (tap targets kept); [#2275](https://github.com/TheurgicDuke771/DataQ/issues/2275) (Snowflake connector 5) parked.

The UI pass (desktop 1440 px and phone 390 and 360 px, 24 routes, and a backend↔frontend
parity audit) found no broken call and no page overflow. It filed [#3115](https://github.com/TheurgicDuke771/DataQ/issues/3115), [#3116](https://github.com/TheurgicDuke771/DataQ/issues/3116), [#3117](https://github.com/TheurgicDuke771/DataQ/issues/3117), [#3118](https://github.com/TheurgicDuke771/DataQ/issues/3118), [#3119](https://github.com/TheurgicDuke771/DataQ/issues/3119), [#3120](https://github.com/TheurgicDuke771/DataQ/issues/3120), [#3121](https://github.com/TheurgicDuke771/DataQ/issues/3121), [#3122](https://github.com/TheurgicDuke771/DataQ/issues/3122), [#3123](https://github.com/TheurgicDuke771/DataQ/issues/3123), and checking a fix found [#3128](https://github.com/TheurgicDuke771/DataQ/issues/3128). The P2 items are a
comparison row that widens Run detail to ~500,000 px, and new-check tiles that a keyboard
cannot reach. The rest are phone-width layout fixes, two parity gaps, and a phone-width e2e
project.
Building #3123 found [#3143](https://github.com/TheurgicDuke771/DataQ/issues/3143) (four routes overflow at 390 px), now fixed. All are
fixed except #3120's tap targets (meets AA; 44 px is an app-wide choice, filed for a decision on
the issue).

## v1.5 — WCAG 2.1 conformance pass [#2520](https://github.com/TheurgicDuke771/DataQ/issues/2520) (2026-12-21 → 12-22)

The conformance report (VPAT 2.5, WCAG edition) was drafted under `docs/`
([#3182](https://github.com/TheurgicDuke771/DataQ/pull/3182)) and, after the owner's edits, published
at `docs/site/security/compliance/accessibility-conformance-report.md` on 2026-12-22
([#3217](https://github.com/TheurgicDuke771/DataQ/pull/3217)). Evidence: axe on every route, the browser walk in `e2e/wcag.spec.ts`, the
Virtual Screen Reader spec ([#3183](https://github.com/TheurgicDuke771/DataQ/pull/3183)), and NVDA, VoiceOver and Orca driven by Guidepup in a
weekly CI lane ([#3184](https://github.com/TheurgicDuke771/DataQ/pull/3184)). Every finding below is fixed and merged:

| | Item | PR |
|---|---|---|
| ✅ | Sign-in card stays readable in dark mode ([#3185](https://github.com/TheurgicDuke771/DataQ/issues/3185)) | [#3186](https://github.com/TheurgicDuke771/DataQ/pull/3186) |
| ✅ | Text fields, selects and date pickers have a border with 3:1 contrast in both themes ([#3179](https://github.com/TheurgicDuke771/DataQ/issues/3179)) | [#3188](https://github.com/TheurgicDuke771/DataQ/pull/3188) |
| ✅ | Status badges and the empty-table text meet 4.5:1 ([#3189](https://github.com/TheurgicDuke771/DataQ/issues/3189), [#3190](https://github.com/TheurgicDuke771/DataQ/issues/3190)) | [#3199](https://github.com/TheurgicDuke771/DataQ/pull/3199), [#3200](https://github.com/TheurgicDuke771/DataQ/pull/3200) |
| ✅ | Decorative icons are hidden from readers; the side navigation is a navigation landmark holding a list of links; every page has one `h1`; every table column header is named ([#3181](https://github.com/TheurgicDuke771/DataQ/issues/3181)) | [#3191](https://github.com/TheurgicDuke771/DataQ/pull/3191), [#3192](https://github.com/TheurgicDuke771/DataQ/pull/3192), [#3193](https://github.com/TheurgicDuke771/DataQ/pull/3193), [#3197](https://github.com/TheurgicDuke771/DataQ/pull/3197) |
| ✅ | The nav is a list of links with the current page marked, not a menu ([#3206](https://github.com/TheurgicDuke771/DataQ/issues/3206)) | [#3207](https://github.com/TheurgicDuke771/DataQ/pull/3207) |
| ✅ | A route change moves focus to the page's `h1` ([#3203](https://github.com/TheurgicDuke771/DataQ/issues/3203)) | [#3205](https://github.com/TheurgicDuke771/DataQ/pull/3205) |
| ✅ | A drawer moves focus into itself when it opens ([#3194](https://github.com/TheurgicDuke771/DataQ/issues/3194)) | [#3196](https://github.com/TheurgicDuke771/DataQ/pull/3196) |
| ✅ | A row's expand button names its row ([#3187](https://github.com/TheurgicDuke771/DataQ/issues/3187)) | [#3198](https://github.com/TheurgicDuke771/DataQ/pull/3198) |
| ✅ | Pages reflow at 320 px and keep their text under WCAG text spacing ([#3180](https://github.com/TheurgicDuke771/DataQ/issues/3180)) | [#3201](https://github.com/TheurgicDuke771/DataQ/pull/3201) |
| ✅ | Toasts are announced once, politely, through one live region ([#3202](https://github.com/TheurgicDuke771/DataQ/issues/3202)) | [#3204](https://github.com/TheurgicDuke771/DataQ/pull/3204) |
| ✅ | The Results runs tables' 30-second refresh can be paused ([#3210](https://github.com/TheurgicDuke771/DataQ/issues/3210)) | [#3211](https://github.com/TheurgicDuke771/DataQ/pull/3211) |
| ✅ | A step-focus test no longer races the render ([#3208](https://github.com/TheurgicDuke771/DataQ/issues/3208)) | [#3209](https://github.com/TheurgicDuke771/DataQ/pull/3209) |
| ✅ | Buttons repeated on every row name their row (found by the 3.2.4 comparison) ([#3212](https://github.com/TheurgicDuke771/DataQ/issues/3212)) | [#3213](https://github.com/TheurgicDuke771/DataQ/pull/3213) |

[#3195](https://github.com/TheurgicDuke771/DataQ/issues/3195) closed (charts are named, have a table view and are one Tab stop). The reader lane's
`@guidepup/guidepup` pulled `plist` below 5.0.1 (GHSA-rwwr-mcmf-whxp); `plist` is floored at
5.0.1 in `pnpm-overrides.json`.

The reader lane on `main` after the merges (2026-12-22): NVDA and VoiceOver, every browser,
passed; Orca passed everything but saving a check, where the move to the suite page's `h1` and
the polite save message race and Orca can drop the message. Filed
[#3215](https://github.com/TheurgicDuke771/DataQ/issues/3215) and fixed by [#3216](https://github.com/TheurgicDuke771/DataQ/pull/3216): an announcement
made as the page changes waits until focus has landed on the new `h1`. All seven reader jobs
then passed. Firefox 162.0.1 (Playwright 1.66.1, 2026-12-22) needed a longer wait after focus
lands, 500 ms instead of 150 ([#3227](https://github.com/TheurgicDuke771/DataQ/issues/3227),
fixed by [#3230](https://github.com/TheurgicDuke771/DataQ/pull/3230)).

## v1.5 — dependency and CodeQL triage, docs audit (2026-12-22)

| | Item | PR |
|---|---|---|
| ✅ | Eleven Dependabot bumps (codeql-action, antd, vite, Playwright, typescript-eslint, @types/react, ruff, pyathena, trino, boto3, mypy), merged one lockfile at a time; mypy 2.5's two new `no-any-return` errors fixed on its PR | [#3168](https://github.com/TheurgicDuke771/DataQ/pull/3168)–[#3178](https://github.com/TheurgicDuke771/DataQ/pull/3178) |
| ✅ | CodeQL: a side effect in an assert, an import read only through a string `cast`, a needless lambda ([#3218](https://github.com/TheurgicDuke771/DataQ/issues/3218)) | [#3220](https://github.com/TheurgicDuke771/DataQ/pull/3220) |
| ✅ | CodeQL: the `usage_telemetry` ↔ `telemetry_settings_service` import cycle; the stored opt-in is read in core ([#3219](https://github.com/TheurgicDuke771/DataQ/issues/3219)). The moved cache re-raised the "unused global" false positive, dismissed as #210 was | [#3221](https://github.com/TheurgicDuke771/DataQ/pull/3221) |
| ✅ | Two flaky tests the bumps exposed: the CPU-bound publish test read runner preemption as broker wait ([#3222](https://github.com/TheurgicDuke771/DataQ/issues/3222)); CheckEdit counted two errors before both rendered ([#3223](https://github.com/TheurgicDuke771/DataQ/issues/3223)) | [#3224](https://github.com/TheurgicDuke771/DataQ/pull/3224), [#3225](https://github.com/TheurgicDuke771/DataQ/pull/3225) |
| ✅ | Docs checked against the code (paths, routes, settings, counts, ADR index, versions, CLI): CLAUDE.md's check kinds and status, the overview's webhook routes, a stale engine comment, README's dbt-import line | [#3228](https://github.com/TheurgicDuke771/DataQ/pull/3228) |
| ✅ | A configuration reference generated from `Settings`: every setting gets a docstring, the page is checked in CI, and an undocumented setting fails the build. The review also corrected `EMAIL_TO`, which is only the workspace fallback list ([#3226](https://github.com/TheurgicDuke771/DataQ/issues/3226)) | [#3229](https://github.com/TheurgicDuke771/DataQ/pull/3229) |
| ✅ | Orca + Firefox save announcement regressed after the bumps ([#3227](https://github.com/TheurgicDuke771/DataQ/issues/3227)): bisected to Firefox 162.0.1 (Playwright 1.66.1), not antd. Orca dropped a toast written 150 ms after page focus landed; 500 ms passes in Firefox and Chromium, 1500 ms ran past the test's window | [#3230](https://github.com/TheurgicDuke771/DataQ/pull/3230) |

## Updating this file

When a PR merges: flip the row it implements (`⬜` → `✅`, or `🟡` if partial) and append
`— [PR #N](https://github.com/TheurgicDuke771/DataQ/pull/N)`; refresh the Snapshot counts;
strike through a carried-over item it closes. Work outside the plan gets its own row with a
note.
