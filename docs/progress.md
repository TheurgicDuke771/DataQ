# DataQ — progress tracker (v1.4)

The live task tracker for the current cycle, updated by every PR that implements a tracked
item (the PR template has a checkbox for it). GitHub milestones are the source of truth for
status; this file is the readable plan. CLAUDE.md §13 carries only the headline.

Earlier cycles: the release tags `v1.0.0` (2026-07-04), `v1.1.0` (2026-08-21), `v1.2.0`
(2026-10-04) and `v1.3.0` (2026-11-28), and the
[changelog](site/reference/changelog.md). Their ledgers and retrospectives are in git
history before 2026-11-29.

| Symbol | Meaning |
|---|---|
| ✅ | Done — PR merged to `main` |
| 🟡 | In progress — open PR or partly shipped |
| ⬜ | Not started |
| ➡️ | Rolled to another milestone, with the reason |

## Snapshot

| | |
|---|---|
| **Cycle** | v1.4 — clearance, 2026-12-02 → 2026-12-16, no new features ([context/roadmap-v1.4.md](../context/roadmap-v1.4.md)). **Closed 2026-12-09 with `v1.4.0`**, a week early. v1.5 starts 2027-01-04 ([context/roadmap-v1.5.md](../context/roadmap-v1.5.md)). |
| **Environment** | No cloud deployment of our own (the test estate was retired 2026-10-03). Since 2026-11-29 a Databricks **Free Edition** workspace gives a live Unity Catalog lane. Its warehouse stays stopped and is started only for a live-verification window, because the free quota is small. Since 2026-12-01 a BigQuery **sandbox** project (no billing account) gives a live BigQuery lane; its tables expire after 60 days and are re-seeded from the harness. Snowflake, Azure and AWS still wait on [#2224](https://github.com/TheurgicDuke771/DataQ/issues/2224). |
| **Open issues** | 38 (2026-12-09, v1.4 closed): v1.5: 29 · Parked (blocked on cloud infrastructure): 9. Every v1.4 milestone is closed once this close merges. |

## Week 0 — repo tidy-up (2026-11-29)

Milestone `v1.4 Week 0 — repo tidy-up`, done before v1.4 planning.

| | Item | PR |
|---|---|---|
| ✅ | Internal history docs removed (ledgers, retros, status history, stories, estate ops log, old roadmaps) | [#2811](https://github.com/TheurgicDuke771/DataQ/pull/2811) |
| ✅ | CLAUDE.md and CONTRIBUTING.md rewritten, section and rule numbers unchanged | [#2812](https://github.com/TheurgicDuke771/DataQ/pull/2812) |
| ✅ | Operate docs 8 → 5 pages; release checklist into deploy/README.md; root CHANGELOG.md a pointer | [#2813](https://github.com/TheurgicDuke771/DataQ/pull/2813) |
| ✅ | Recommended usage merged into Best practices | [#2814](https://github.com/TheurgicDuke771/DataQ/pull/2814) |
| ✅ | Agents, skills and configs aligned with the rewritten docs | [#2815](https://github.com/TheurgicDuke771/DataQ/pull/2815) |
| ✅ | Performance baseline reorganised by topic | [#2823](https://github.com/TheurgicDuke771/DataQ/pull/2823) |
| ✅ | Security and architecture overviews rewritten against the code | [#2828](https://github.com/TheurgicDuke771/DataQ/pull/2828) |
| ✅ | Datasources guide, features tour and feature matrix rewritten | [#2831](https://github.com/TheurgicDuke771/DataQ/pull/2831) |
| ✅ | AGENTS.md points at CLAUDE.md; ADF webhook auth corrected | [#2832](https://github.com/TheurgicDuke771/DataQ/pull/2832) |
| ✅ | Deploy runbook and settings template rewritten | [#2835](https://github.com/TheurgicDuke771/DataQ/pull/2835) |
| ✅ | Low-hanging fruit: client test types (#2809), stale error text (#2829), LLM disclosure (#2826), legacy ODCS rule export (#2672), one login per coverage profile refresh (#2674), result rollup recount (#2756), session retention (#2825), croniter 7 groundwork (#2804, partial) | [#2837](https://github.com/TheurgicDuke771/DataQ/pull/2837)–[#2844](https://github.com/TheurgicDuke771/DataQ/pull/2844) |
| ✅ | LLM output retention: content cleared after 90 days, record kept for the audit window (#2824) | [#2855](https://github.com/TheurgicDuke771/DataQ/pull/2855) |
| ✅ | Dependabot batch: filelock, boto3, type stubs, globals, recharts, monaco, vite 8.4 (second dev server needs `--bypass-lock`), typescript-eslint 8.74 (`rolldownOptions.codeSplitting`). Held: databricks-sql-connector 4.10 ([#2846](https://github.com/TheurgicDuke771/DataQ/pull/2846)) until the #2575 live run | #2845, #2847–#2854 |
| ✅ | Live Unity Catalog run on the post-teardown driver changes ([#2575](https://github.com/TheurgicDuke771/DataQ/issues/2575)): pinned versions, tag masking, warehouse lineage, `PERF_UC_*` on 1M rows on both lanes, and connector 4.10, whose output was identical to 4.8 | — |
| ✅ | UC query-limit cancel text recognised (#2856) | [#2857](https://github.com/TheurgicDuke771/DataQ/pull/2857) |
| ✅ | Profiling a UC ARRAY column no longer returns a 500 (#2858) | [#2872](https://github.com/TheurgicDuke771/DataQ/pull/2872) |
| ✅ | A MAP or VARIANT column no longer fails a whole UC profile: UC declares per-column aggregate capabilities (#2859) | [#2873](https://github.com/TheurgicDuke771/DataQ/pull/2873) |
| ✅ | `dataq-client` installs next to httpx 0.29; CI tests the built wheel in a clean environment (#2871) | [#2874](https://github.com/TheurgicDuke771/DataQ/pull/2874) |
| ✅ | Generic-unit NumPy NaT dropped from the jsonsafe tests (#2875) | [#2876](https://github.com/TheurgicDuke771/DataQ/pull/2876) |
| ✅ | Live BigQuery run on a sandbox project (no billing): connection test, catalog browse, profiler (STRUCT, ARRAY), column checks, freshness on TIMESTAMP and DATETIME, volume, aggregate, schema drift, custom SQL, mixed-case names, the byte cap refusing a query, and a `dataViewer` + `jobUser` identity refused DDL. Filed #2878, #2879 | — |
| ✅ | Dependabot batch 2: mypy 2.4.1, pytest-asyncio 1.5, httpx 0.29, pydantic 2.14.4 (`openapi.json` regenerated: the Decimal string pattern is no longer emitted), databricks-sql-connector 4.10, eslint-config-prettier, eslint-plugin-react-refresh, react-router-dom, @playwright/test, @axe-core/playwright | #2846, #2862–#2870 |

Findings filed rather than fixed in these PRs: #2816–#2822 (performance limitations),
#2824–#2827 (retention, LLM disclosure, Azure plaintext hops), #2829–#2830 (stale error text,
reserved-word targets), #2833–#2834 (image owner, Azure provider registrations). Since fixed:
#2824, #2826, #2829. Filed later: #2856 (UC timeout text), #2858–#2859 (UC profile on ARRAY and MAP),
#2860 (one dbt connection per environment), #2871 (client httpx cap), #2875 (generic NumPy NaT
in tests), #2878–#2879 (BigQuery live run: byte-cap explanation bypassed on the GX path,
`results.duration_ms` never written), #2880 (anyio under pytest 10). Since fixed: #2856, #2858,
#2859, #2871, #2875. Still open: #2860, rolled to v1.5.

## Week 1 — live-found bugs, dependencies & CI (2026-12-02 → 12-08)

Milestone `v1.4 Week 1 — live-found bugs, dependencies & CI`.

| | Item | PR |
|---|---|---|
| ✅ | Byte-cap explanation on the GX check and monitor paths, BigQuery; the `mssql` sibling's Fabric explanations now reach a check's error too ([#2878](https://github.com/TheurgicDuke771/DataQ/issues/2878)) | [#2918](https://github.com/TheurgicDuke771/DataQ/pull/2918) |
| ✅ | `results.duration_ms` recorded for each check ([#2879](https://github.com/TheurgicDuke771/DataQ/issues/2879)) | [#2921](https://github.com/TheurgicDuke771/DataQ/pull/2921) |
| ✅ | Reserved-word table or schema names: a lower-case reserved word is quoted on every path but Snowflake ([#2830](https://github.com/TheurgicDuke771/DataQ/issues/2830)); the Snowflake case is parked as [#2919](https://github.com/TheurgicDuke771/DataQ/issues/2919) | [#2920](https://github.com/TheurgicDuke771/DataQ/pull/2920) |
| ✅ | croniter 7: the suite's audience is notified when a schedule stops firing, then the bump ([#2804](https://github.com/TheurgicDuke771/DataQ/issues/2804)) | [#2922](https://github.com/TheurgicDuke771/DataQ/pull/2922), [#2923](https://github.com/TheurgicDuke771/DataQ/pull/2923) |
| ✅ | Image owner derived from the repository owner for forks: workflows, OpenTofu stacks, the GHCR compose file and the kind smoke ([#2833](https://github.com/TheurgicDuke771/DataQ/issues/2833)) | [#2925](https://github.com/TheurgicDuke771/DataQ/pull/2925) |
| ✅ | Release-tag Pages deployment stuck: the tag run hands a stalled deployment to a `main`-ref redeploy that checks the version ([#2807](https://github.com/TheurgicDuke771/DataQ/issues/2807)) | [#2931](https://github.com/TheurgicDuke771/DataQ/pull/2931) |
| ✅ | Frontend test hygiene: one `setupUser()` without the keystroke timer, enforced by lint ([#2772](https://github.com/TheurgicDuke771/DataQ/issues/2772)) | [#2932](https://github.com/TheurgicDuke771/DataQ/pull/2932) |
| ➡️ | axe crashing Firefox on the trend drawer ([#2759](https://github.com/TheurgicDuke771/DataQ/issues/2759)): root-caused to a Firefox bug (an ARIA reflection property read from both the page and Playwright's utility world), fixed upstream in Playwright 1.66's Firefox. Rolled to v1.5: the Firefox skip comes out with that bump | — |
| ✅ | `anyio>=4.16` before pytest 10 ([#2880](https://github.com/TheurgicDuke771/DataQ/issues/2880)) | [#2917](https://github.com/TheurgicDuke771/DataQ/pull/2917) |
| ✅ | Docs: BigQuery live-verified on the sandbox; GCS still emulator-only | [#2935](https://github.com/TheurgicDuke771/DataQ/pull/2935) |
| ✅ | OTP floor tests assert the recorded sleeps, not a wall-clock budget; they flaked on a slow runner ([#2924](https://github.com/TheurgicDuke771/DataQ/issues/2924)) | [#2926](https://github.com/TheurgicDuke771/DataQ/pull/2926) |
| ✅ | `cross-spawn` 7.1.2 for a critical advisory published 12-01 (dev-only, Windows-only; it failed the lockfile audit on every PR) | [#2882](https://github.com/TheurgicDuke771/DataQ/pull/2882) |
| ✅ | `minimatch` 11.0.11 for a high advisory published 12-01 (dev-only); it turned the scheduled `main` run red on an unchanged commit ([#2893](https://github.com/TheurgicDuke771/DataQ/issues/2893)) | [#2894](https://github.com/TheurgicDuke771/DataQ/pull/2894) |
| ✅ | Mobile scrim E2E taps beside the drawer, not under it; WebKit failed it every time on the weekly lane ([#2896](https://github.com/TheurgicDuke771/DataQ/issues/2896)) | [#2897](https://github.com/TheurgicDuke771/DataQ/pull/2897) |
| ✅ | Admin membership E2E waits for the list before clicking "Add member"; a layout shift made Firefox miss the click ([#2898](https://github.com/TheurgicDuke771/DataQ/issues/2898)) | [#2899](https://github.com/TheurgicDuke771/DataQ/pull/2899) |
| ✅ | Dependabot batch 3 (12-08): boto3, axios, fastapi, @vitejs/plugin-react, @playwright/test (cross-browser lane 147/147 on all three engines), pyarrow, azure-identity, @testing-library/user-event, recharts, globals, mutmut, fastmcp, sqlalchemy-bigquery (compiled SQL identical to 1.18), certifi (seven roots dropped; changelog entry), vite, prettier. Held: Snowflake and Athena driver majors and cryptography 51 ([#2900](https://github.com/TheurgicDuke771/DataQ/pull/2900), [#2908](https://github.com/TheurgicDuke771/DataQ/pull/2908)) | #2883, #2885–#2888, #2891–#2892, #2903–#2905, #2910–#2915 |

Clearing `main`'s CI and the Dependabot queue (12-08) closed #2890 (snowflake-sqlalchemy 2 waits on the Snowflake pair, #2275), #2889 (became pyathena 5.0 on rebase) and #2906 (cryptography 51 cannot resolve under msal's cap), and left #2884 open: the OTel group moved to SDK 1.46, which no Azure exporter release accepts yet. Filed: #2895 (dompurify override no longer needed), #2901 (pyathena 5.x, parked), #2902 (WebKit flake in the comparison editor spec), #2907 (cryptography 51), #2909 (index-binding audit flake).

Week 1 closed 2026-12-08 with every item shipped or rolled by name. Filed this week: [#2919](https://github.com/TheurgicDuke771/DataQ/issues/2919) (the Snowflake reserved-word case, parked: it needs a live Snowflake), [#2924](https://github.com/TheurgicDuke771/DataQ/issues/2924) (OTP floor flake, since fixed), [#2936](https://github.com/TheurgicDuke771/DataQ/issues/2936) (say what the Free Edition lane has re-verified for Unity Catalog) and [#2937](https://github.com/TheurgicDuke771/DataQ/issues/2937) (a slow runner apt mirror times out `playwright install-deps`). #2936 and #2937 are in Week 2. #2933 and #2934 were duplicates of fixes merged the same morning and are closed.

## Week 2 — measure & decide, docs & release (2026-12-09 → 12-16)

Milestone `v1.4 Week 2 — measure & decide, docs & release`.

| | Item | PR |
|---|---|---|
| ✅ | Flat-file monitors read only the columns they name, Parquet only ([#2816](https://github.com/TheurgicDuke771/DataQ/issues/2816)) | [#2945](https://github.com/TheurgicDuke771/DataQ/pull/2945) |
| ✅ | Admission row prices measured on the 2 GiB rig: 4 KiB a sampled row, 2 KiB a comparison side row, per-check `max_rows` ([#2822](https://github.com/TheurgicDuke771/DataQ/issues/2822)) | [#2947](https://github.com/TheurgicDuke771/DataQ/pull/2947) |
| ➡️ | Perf findings measured and documented, fix rolled to v1.5: widely-failing checks at the Parquet cap peak at 1,888 MiB ([#2818](https://github.com/TheurgicDuke771/DataQ/issues/2818)); `contain_set` pulls the whole distinct set (+608 MiB on PostgreSQL) ([#2819](https://github.com/TheurgicDuke771/DataQ/issues/2819)); Iceberg dictionary-text blind spot, 0.37× at worst ([#2820](https://github.com/TheurgicDuke771/DataQ/issues/2820)) | [#2948](https://github.com/TheurgicDuke771/DataQ/pull/2948) |
| ➡️ | Audit-chain verify memory, ~575 B a row: needs an index-backed walk ([#2821](https://github.com/TheurgicDuke771/DataQ/issues/2821)) | — |
| ➡️ | Iceberg sampling: decided to build in v1.5, through the Arrow batch reader ([#2817](https://github.com/TheurgicDuke771/DataQ/issues/2817)) | — |
| ➡️ | WCAG 2.1 AA conformance report: needs a person at a screen reader ([#2520](https://github.com/TheurgicDuke771/DataQ/issues/2520)) | — |
| ✅ | Marketplace-listing readiness checklist: Code of Conduct, SOC 2 / pen test deferred until demand (ADR 0031 amendment); listing steps wait for a hosted offer ([#732](https://github.com/TheurgicDuke771/DataQ/issues/732)) | [#2950](https://github.com/TheurgicDuke771/DataQ/pull/2950) |
| ➡️ | conda → uv evaluation written up; the decision rolls to v1.5 ([#2523](https://github.com/TheurgicDuke771/DataQ/issues/2523)) | — |
| ➡️ | Stretch: Babelfish stand-in for the SQL Server lane ([#2312](https://github.com/TheurgicDuke771/DataQ/issues/2312)) | — |
| ✅ | Carried from Week 1: dompurify floor ([#2895](https://github.com/TheurgicDuke771/DataQ/issues/2895)), WebKit comparison-editor flake ([#2902](https://github.com/TheurgicDuke771/DataQ/issues/2902)), index-binding audit flake ([#2909](https://github.com/TheurgicDuke771/DataQ/issues/2909)), Free Edition UC re-verification scope ([#2936](https://github.com/TheurgicDuke771/DataQ/issues/2936)), slow apt mirror ([#2937](https://github.com/TheurgicDuke771/DataQ/issues/2937)) | [#2940](https://github.com/TheurgicDuke771/DataQ/pull/2940) · [#2943](https://github.com/TheurgicDuke771/DataQ/pull/2943) · [#2939](https://github.com/TheurgicDuke771/DataQ/pull/2939) · [#2944](https://github.com/TheurgicDuke771/DataQ/pull/2944) · [#2942](https://github.com/TheurgicDuke771/DataQ/pull/2942) |
| ✅ | Close: `v1.4.0`, changelog, CLAUDE.md §13, this file, retro | [#2952](https://github.com/TheurgicDuke771/DataQ/pull/2952) |

Rolled to v1.5 by name: the resilience epic [#2636](https://github.com/TheurgicDuke771/DataQ/issues/2636)
with all its children (an epic's children follow the epic; it holds a net-new surface and a
cloud-blocked item), #2860, #2528, #2498, #2490, #1689, #1690, #717, #2275 (and #1708, since closed as deferred until demand). Parked as
blocked on cloud infrastructure: #2224, #2834, #2827, #2641, #2613, #505, #2309, and since
Week 1 #2901 (pyathena 5.x) and #2919 (Snowflake reserved words).

Filed in Week 2, all v1.5: [#2941](https://github.com/TheurgicDuke771/DataQ/issues/2941) (the openapi-python-client httpx conflict), [#2946](https://github.com/TheurgicDuke771/DataQ/issues/2946) (range
reads aren't pinned to one object version), [#2949](https://github.com/TheurgicDuke771/DataQ/issues/2949) (the Iceberg row cap is width-blind). [#1708](https://github.com/TheurgicDuke771/DataQ/issues/1708)
(external pen test) is closed as deferred until demand, per the ADR 0031 amendment. Dependabot
[#2884](https://github.com/TheurgicDuke771/DataQ/pull/2884) was closed: the Azure exporter caps the OpenTelemetry SDK below the 1.46 it proposed.

## Carried over from v1.3

- **Waiting on a cloud instance ([#2224](https://github.com/TheurgicDuke771/DataQ/issues/2224)):** [#2275](https://github.com/TheurgicDuke771/DataQ/issues/2275) SQLAlchemy 2.1 · [#2613](https://github.com/TheurgicDuke771/DataQ/issues/2613) Redshift statement timeout · [#505](https://github.com/TheurgicDuke771/DataQ/issues/505) AWS + GCP deploy IaC · [#2309](https://github.com/TheurgicDuke771/DataQ/issues/2309) keyless auth.
- **Waiting on a person or a third party:** [#2520](https://github.com/TheurgicDuke771/DataQ/issues/2520) manual screen-reader pass · ~~[#1708](https://github.com/TheurgicDuke771/DataQ/issues/1708) external pen test~~ (deferred until demand) · ~~[#732](https://github.com/TheurgicDuke771/DataQ/issues/732) listing decisions~~ (decided in Week 2).
- **Decided for v1.4:** ~~[#2523](https://github.com/TheurgicDuke771/DataQ/issues/2523) conda → uv (revisit)~~ (written up, decision in v1.5) · ~~[#2804](https://github.com/TheurgicDuke771/DataQ/issues/2804) croniter 7~~ (done in Week 1) · ~~[#2312](https://github.com/TheurgicDuke771/DataQ/issues/2312) Babelfish stand-in~~ (rolled to v1.5).
- ~~Everything else open is in `v1.3 Backlog`, to be re-homed by the v1.4 plan.~~ (re-homed; `v1.3 Backlog` is closed)

## Retro — v1.4 (2026-12-02 → 2026-12-09)

Planned as two weeks of clearance; closed a week early. Each of the 44 issues open at the plan
has a decision: fixed, closed with a reason, rolled to v1.5 by name, or parked as blocked on
cloud infrastructure. 98 PRs merged after `v1.3.0`, this close included. No migration, so `v1.4.0`
rolls back to `v1.3.0` images on the same schema.

**What worked**

- **Measuring before deciding changed answers.** The Week 2 perf findings were each run on the
  2 GiB rig before a verdict. Two verdicts moved because of it: the failing-check residual looked
  acceptable at the CSV cap (1,164 MiB) and was not at the Parquet cap (1,888 MiB), and the
  row-shaped admission price split into a sample price (4 KiB) and a comparison price (2 KiB)
  once comparisons were measured on their own.
- **Review on every PR caught real defects, not style.** Projecting a CSV read let a ragged row
  through that the checks refuse; a comparison estimate ignored the check's own `max_rows`; a
  claimed headroom figure left out the second worker child; a conduct-report route depended on
  a repository setting nobody had turned on.
- **Decisions the maintainer owns were asked once, with a recommendation**, and recorded where
  they bind: Iceberg sampling (build in v1.5), the Code of Conduct contact, and SOC 2 / pen
  testing deferred until demand (ADR 0031 amendment).

**What didn't**

- **A verdict was written before the deciding measurement.** "Accepted" went into the first
  draft of the frame-lane decision on a Parquet object at half the cap. Measure the case the
  cap admits, not the convenient one.
- **A squash merge closed two issues the PR had rolled.** The first commit said `Closes`; a
  fixup changed the decision and the PR body, but the squash message keeps every commit
  message. Keep closing keywords out of commit messages on a PR whose outcome can change.
- **Local tooling cost time twice:** a formatter that is not the repo's (Black, not
  `ruff format`) reformatted untouched code, and the `git checkout` that undid it also dropped
  the unstaged edits.

**Carried into v1.5**

The rolled items are in [context/roadmap-v1.5.md](../context/roadmap-v1.5.md): Iceberg sampling
and a width-aware Iceberg cap, the four perf residuals with their numbers, range reads pinned to
one object version, the conda → uv decision, the conformance report's human pass, and the
Babelfish stand-in.

## Updating this file

When a PR merges: flip the row it implements (`⬜` → `✅`, or `🟡` if partial) and append
`— [PR #N](https://github.com/TheurgicDuke771/DataQ/pull/N)`; refresh the Snapshot counts;
strike through a carried-over item it closes. Work outside the plan gets its own row with a
note.
