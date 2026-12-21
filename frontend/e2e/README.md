# Browser E2E (Playwright)

Drives the **real app in a browser** under dev-bypass auth against the seeded
demo dataset — the other half of the full-stack smoke (#128). The httpx API
smoke (`backend/scripts/e2e_smoke.py`) proves `HTTP → service → DB`; this proves
the React UI a user actually clicks: `browser → Vite proxy → api → DB`.

> Live `test()`/runs against real Snowflake/S3/etc. stay out of scope (no creds
> locally — the documented deferred smoke). The connectivity tests here
> **fail-soft**; the specs assert the health/error path renders, not that a real
> datasource is reachable.

## Specs

| Spec                          | Covers                                                                                                                                                                                                                                       |
| ----------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `smoke.spec.ts`               | dev-bypass auth, app shell, sider nav                                                                                                                                                                                                        |
| `connections.spec.ts`         | seeded connections grouped by type, "Test all" health path                                                                                                                                                                                   |
| `suites.spec.ts`              | seeded suite → checks; check + suite authoring round-trips                                                                                                                                                                                   |
| `datasource-browse.spec.ts`   | run-target browse pickers (UC catalog → schema → table, S3 folder → file); listings answered by `page.route`                                                                                                                                 |
| `results.spec.ts`             | seeded runs, run-detail drill-down, pipeline-runs feed                                                                                                                                                                                       |
| `schedules.spec.ts`           | SchedulesPanel: add / pause / delete + invalid-cron 422 path                                                                                                                                                                                 |
| `trigger-bindings.spec.ts`    | TriggersPanel: bind pipeline / disable / remove (seeded ADF connection)                                                                                                                                                                      |
| `notifications.spec.ts`       | NotificationsPanel: threshold routing persisted across reload; write-only webhook affordance                                                                                                                                                 |
| `a11y.spec.ts`                | axe-core (`@axe-core/playwright`) scan of every route in both themes, ratcheted against a baseline — see below                                                                                                                               |
| `keyboard.spec.ts`            | keyboard-only traversal in a real browser: skip link, focus follows navigation, runs/assets/suites open without a mouse                                                                                                                      |
| `wcag.spec.ts`                | browser evidence for the conformance report: every route tabbed through with no trap and no change on focus, focus visible by screenshot, 200 % zoom, landscape, tooltip on hover or focus, form errors                                      |
| `screen-reader.spec.ts`       | what a screen reader is given (Virtual Screen Reader): banner and main landmarks on every route, a dialog's name, a field's error, a saved change's announcement; the missing navigation landmark and level-1 headings are expected failures |
| `dashboard.spec.ts`           | Dashboard KPI cards, trend / per-suite / recent runs with seeded data, the get-started first-run path                                                                                                                                        |
| `check-editor.spec.ts`        | check-editor variants: freshness / volume / anomaly monitors, Monaco custom SQL, comparison                                                                                                                                                  |
| `assets.spec.ts`              | Assets tree drill-down, the "All assets" table lens, health across ≥2 suites on a shared asset                                                                                                                                               |
| `lineage-graph.spec.ts`       | lineage graph on an asset (depth ≥2 both ways, clickable nodes) + its mobile scroll containment                                                                                                                                              |
| `admin.spec.ts`               | admin pages: overview health signals, deep links, integrations, compliance/audit chain, DSR, member roles + admission                                                                                                                        |
| `seasonal-calendar.spec.ts`   | Admin → Calendar add / edit / delete, a refused delete naming the attached check, the per-period trend's seasonal overlays (history answered by `page.route`)                                                                                |
| `roles.spec.ts`               | per-role perspectives (ADR 0033): admin / member / viewer, using the PATs `seed_dev` mints                                                                                                                                                   |
| `mobile-nav.spec.ts`          | 390px overlay nav: drawer instead of an inline sider, scrim closes without navigating                                                                                                                                                        |
| `share-drawer-mobile.spec.ts` | share drawer at 390px stays on-screen                                                                                                                                                                                                        |

## Accessibility floor (#1670)

`a11y.spec.ts` runs axe-core over **every route** — the list pages, the seven admin sub-pages,
profile, 404, and the id-addressed authoring/detail routes (ids resolved through the API) — once
per theme. Dark surfaces are keyed `route:/…@dark`, and each scan asserts `data-theme` first, so a
dark scan that silently rendered light cannot pass. Add a route to `App.tsx` and it belongs here
too. (The sign-in screen has no dev-bypass equivalent — `e2e-otp/a11y.spec.ts` covers it; its card
is white in both themes.) Each scan waits for the page to finish loading (`scripts/a11y/settle.ts`)
— a scan that lands mid-load sees fewer violations and the ratchet cannot tell. It also asserts each route's own loaded content first (a seeded row, a seeded card, a field only a fetched record fills), because a page that holds still on a fallback or a failed-fetch state passes `settle` too; a route that fetches nothing is marked `STATIC` in the spec. Only
`serious`/`critical` violations are kept. It **ratchets** against the committed
`frontend/a11y-baseline.json` (shared with the Vitest component lane in
`tests/a11y/components.a11y.test.tsx` via `frontend/scripts/a11y/ratchet.ts`) rather than requiring
every existing violation fixed first — a run fails only on a violation NOT already in the baseline.

Regenerate it deliberately (never by hand-editing the JSON) with `pnpm a11y:baseline` — it needs
the same stack this lane already needs (below), plus the OTP stack for the sign-in half; explain
the diff in your PR when you do.

antd Select gotchas (learned per spec, reuse these): rc-select pre-highlights
option 0 when nothing is selected, so `Enter` alone takes the first option and
`ArrowDown`+`Enter` takes the **second**; option nodes live in an off-viewport
rc-virtual-list measurement container, so `getByRole('option').click()` is
flaky — prefer keyboard navigation with the arrow-delta computed from the
currently rendered value (see `notifications.spec.ts`).

## Run it locally

1. Bring up the stack and seed the demo data:

   ```bash
   # dev-bypass is a contributor opt-in — see CONTRIBUTING.md "Developer bypass"
   docker compose up -d            # postgres + redis + openbao + api + worker + beat + frontend
   uv run python -m backend.scripts.seed_dev
   ```

2. Install browsers once, then run:

   ```bash
   cd frontend
   pnpm install
   pnpm exec playwright install --with-deps chromium
   pnpm e2e            # headless
   pnpm e2e:ui         # Playwright UI mode (watch/debug)
   ```

The config (`playwright.config.ts`) targets `E2E_BASE_URL` (default
`http://localhost:3000`) and **reuses** the already-running compose/`pnpm dev`
server on :3000. Point it elsewhere with `E2E_BASE_URL=… pnpm e2e`.

> On a stack that predates a compose-env or seed change, recreate + reseed
> first — container env is a create-time snapshot: `docker compose up -d api`
> then re-run the seed (it's idempotent and backfills what it can).

## In CI

The `frontend-e2e` job in `.github/workflows/ci.yml` spins up Postgres + Redis,
pip-installs the backend, runs migrations, seeds the demo data, launches
`uvicorn` on :8000, then lets Playwright start its own Vite dev server on :3000
(`VITE_API_PROXY_TARGET=http://localhost:8000`) and run the specs. No Azure /
real datasource credentials are involved — dev-bypass only.

### Firefox and WebKit, weekly

Every PR runs the specs on Chromium only. Once a week (Mondays, 05:17 UTC) and on a
**Run workflow** by hand, the same job also runs them on Firefox and WebKit, after Chromium
and from a fresh seed per browser: the Chromium run offboards the fixture users the admin
specs act on, and the seed re-mints them. Each browser's report is uploaded as
`playwright-report-cross-browser`. Locally:

```bash
pnpm exec playwright install --with-deps firefox webkit
E2E_CROSS_BROWSER=1 pnpm e2e --project=firefox   # or webkit; reseed between browsers
```

Without `E2E_CROSS_BROWSER=1` the two projects do not exist, so `pnpm e2e` stays on Chromium.
A browser-specific exception in a spec names its reason and issue beside it.

## Live smoke (opt-in — never in CI)

Read-only specs in `e2e-live/` run against the **deployed** app with **real
OIDC**, activated only when `E2E_LIVE_BASE_URL` is set (CI never sets it):

```bash
E2E_LIVE_BASE_URL=https://<your-dataq-frontend-host> pnpm e2e
# optional: E2E_LIVE_SUITE="Snowflake — Orders (all paths)" (the suite the specs open)
```

First run opens a **headed** browser — complete the sign-in (MFA included);
the session's `sessionStorage` is captured to the gitignored
`e2e-live/.auth/session.json` and reused while fresh (~40 min; oidc-client-ts
keeps the user in sessionStorage, which Playwright's `storageState` cannot
capture — hence the custom setup). The specs then run headless and read-only:
dashboard KPIs, the live suite + its checks, a run detail.

Mutating live verification (trigger runs, alert delivery, MCP queries) is the
manual checklist in the docs-site **Runbook**. The API-level counterpart is
`backend/scripts/e2e_smoke.py` with `DATAQ_API` + `DATAQ_BEARER`.
