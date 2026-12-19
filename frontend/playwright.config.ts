import { defineConfig, devices } from '@playwright/test';

// Browser E2E — drives the *real* app in a browser (dev-bypass auth, the seeded
// demo dataset), the missing other half of the full-stack smoke (#128). The
// httpx API smoke (backend/scripts/e2e_smoke.py) proves HTTP→service→DB; this
// proves the React app a user actually clicks.
//
// It assumes a running stack reachable at E2E_BASE_URL (default the compose
// frontend on :3000, whose Vite proxy forwards /api → the api service). Bring it
// up first: `docker compose up` + `python -m backend.scripts.seed_dev`.
//
// Locally the `webServer` block reuses that already-running :3000 dev server. In
// CI it starts its own `pnpm dev` (the backend is launched by the workflow step
// before Playwright runs). See frontend/e2e/README.md.
// Opt-in LIVE-SMOKE lane (never in CI): set E2E_LIVE_BASE_URL to the deployed
// frontend and the config flips to the read-only specs in ./e2e-live — no
// webServer, real OIDC (a headed global-setup captures your login's
// sessionStorage once; oidc-client-ts stores the user there, which is why
// Playwright's cookie/localStorage `storageState` can't do this). CI never
// sets the variable, so the CI matrix is untouched. See e2e/README.md.
// Email-OTP lane (ADR 0032, #736), opt-in via E2E_OTP=1 — set by CI's
// `frontend-e2e` job. It needs a SECOND backend, because the auth seam picks its
// mode at import time and OTP wins over dev-bypass: one process cannot serve both
// lanes. So the lane is a second api on :8100 (OTP-configured, talking to the
// local SMTP sink) behind a second Vite dev server on :3100. Both are started by
// `scripts/e2e-otp-stack.sh`; Playwright starts only the Vite half.
//
// Auth mode is injected per page as `window.__DATAQ_CONFIG__` — the EXACT
// production contract (nginx renders that global from DATAQ_AUTH_* env), so the
// lane exercises the shipped runtime-config path rather than a build-time flag.
// See frontend/e2e-otp/README.md.
const liveBaseURL = process.env.E2E_LIVE_BASE_URL;
const otpEnabled = !liveBaseURL && process.env.E2E_OTP === '1';
const otpBaseURL = process.env.E2E_OTP_BASE_URL || 'http://localhost:3100';
const baseURL = liveBaseURL || process.env.E2E_BASE_URL || 'http://localhost:3000';
// Docs capture lane (docs redesign) — screenshots + short videos for docs/site,
// against the scratch dev-bypass stack from scripts/docs/capture-stack.sh.
// Opt-in via E2E_DOCS=1; never in CI.
const docsEnabled = !liveBaseURL && process.env.E2E_DOCS === '1';
const docsBaseURL = process.env.E2E_DOCS_BASE_URL || 'http://127.0.0.1:3001';
// Static-demo lane (#2419), opt-in via E2E_DEMO. `capture` records the API responses behind
// every route of the seeded dev-bypass stack; `smoke` drives the built demo (dist-demo/) from a
// static server that behaves like GitHub Pages, with no API at all. See e2e-demo/README.md.
const demoLane = liveBaseURL ? undefined : process.env.E2E_DEMO;
// The weekly cross-browser lane: the same dev-bypass specs on Firefox and WebKit. Off by default,
// so `pnpm e2e` (and every PR) stays on Chromium alone.
const crossBrowser = !liveBaseURL && process.env.E2E_CROSS_BROWSER === '1';
const demoBase = process.env.DEMO_BASE || '/DataQ/demo/';
const demoPort = process.env.E2E_DEMO_PORT || '4173';
const demoSmokeURL = `http://127.0.0.1:${demoPort}${demoBase}`;

// Phone-only specs skip the desktop chromium project; the axe scan runs on both.
const MOBILE_ONLY = ['narrow-layout.spec.ts'];

export default defineConfig({
  testDir: liveBaseURL ? './e2e-live' : './e2e',
  fullyParallel: true,
  // Fail the build if a `test.only` is committed; flaky-retry only in CI.
  forbidOnly: !!process.env.CI,
  retries: process.env.CI ? 2 : 0,
  // Live smoke serializes (workers 1): one captured session, remote target.
  workers: liveBaseURL ? 1 : process.env.CI ? 1 : undefined,
  reporter: process.env.CI ? [['list'], ['html', { open: 'never' }]] : 'list',
  timeout: liveBaseURL ? 60_000 : 30_000,
  expect: { timeout: liveBaseURL ? 15_000 : 10_000 },
  globalSetup: liveBaseURL ? './e2e-live/global-setup.ts' : undefined,
  use: {
    baseURL,
    trace: 'on-first-retry',
    screenshot: 'only-on-failure',
  },
  projects: [
    liveBaseURL
      ? { name: 'live-smoke', use: { ...devices['Desktop Chrome'] } }
      : {
          name: 'chromium',
          use: { ...devices['Desktop Chrome'] },
          testIgnore: MOBILE_ONLY,
        },
    // A phone (touch, mobile viewport) on every PR: the layout spec and the axe scan.
    ...(liveBaseURL
      ? []
      : [
          {
            name: 'mobile',
            use: { ...devices['Pixel 7'] },
            testMatch: [...MOBILE_ONLY, 'a11y.spec.ts'],
          },
        ]),
    ...(crossBrowser
      ? [
          { name: 'firefox', use: { ...devices['Desktop Firefox'] } },
          { name: 'webkit', use: { ...devices['Desktop Safari'] } },
        ]
      : []),
    // Own testDir + baseURL, so the dev-bypass specs above are untouched by it.
    ...(docsEnabled
      ? [
          {
            name: 'docs-capture',
            testDir: './e2e-docs',
            use: {
              ...devices['Desktop Chrome'],
              baseURL: docsBaseURL,
              viewport: { width: 1440, height: 900 },
              deviceScaleFactor: 2,
              colorScheme: 'light' as const,
            },
            timeout: 90_000,
            expect: { timeout: 20_000 },
          },
        ]
      : []),
    ...(demoLane === 'capture'
      ? [
          {
            name: 'demo-capture',
            testDir: './e2e-demo',
            testMatch: 'capture.spec.ts',
            use: {
              ...devices['Desktop Chrome'],
              baseURL: process.env.E2E_DEMO_BASE_URL || baseURL,
            },
          },
        ]
      : []),
    ...(demoLane === 'smoke'
      ? [
          {
            name: 'demo-smoke',
            testDir: './e2e-demo',
            testMatch: 'smoke.spec.ts',
            use: { ...devices['Desktop Chrome'], baseURL: demoSmokeURL },
          },
        ]
      : []),
    ...(otpEnabled
      ? [
          {
            name: 'otp',
            testDir: './e2e-otp',
            use: { ...devices['Desktop Chrome'], baseURL: otpBaseURL },
            // Per-project override, `chromium` untouched: the #573/#1123 precedent
            // (a slow SHARED CI runner, not a wrong wait) applied here. Every spec
            // that calls signIn.complete() drives a REAL second api + SMTP sink
            // (scripts/e2e-otp-stack.sh) through a genuine sign-in, and #1153
            // found the fixture's own synchronization legitimately needs up to
            // ~20s (the /me response) + ~3s (render) + a close-animation wait for
            // the first-login profile-completion prompt (#1139) on a contended
            // runner — that's correct, not a bug (see fixtures.ts), so the specs'
            // 30s budget was the thing exhausting, not the waits. Root-caused via
            // three straight CI runs (30762500904, 30771559194, 30772079151) each
            // green locally and red only on the shared runner. `expect.timeout`
            // is bumped proportionally for the same reason: signin/session specs
            // lean on bare `expect(locator).toBeVisible()` for post-sign-in
            // transitions, not just `waitFor`.
            timeout: 90_000,
            expect: { timeout: 20_000 },
          },
        ]
      : []),
  ],
  webServer:
    // A capture pointed at its own stack needs no server from here.
    liveBaseURL || docsEnabled || (demoLane === 'capture' && process.env.E2E_DEMO_BASE_URL)
      ? undefined
      : demoLane === 'smoke'
        ? [
            {
              command: 'node e2e-demo/pages-server.mjs',
              url: demoSmokeURL,
              reuseExistingServer: false,
              env: { DEMO_BASE: demoBase, E2E_DEMO_PORT: demoPort },
            },
          ]
        : [
            {
              command: 'pnpm dev --host --port 3000',
              url: baseURL,
              // Locally: reuse the compose/`pnpm dev` server already on :3000. In CI:
              // start a fresh one (the api is already up on :8000 from a prior step).
              reuseExistingServer: !process.env.CI,
              timeout: 120_000,
              env: {
                VITE_AUTH_DEV_BYPASS: 'true',
                VITE_API_PROXY_TARGET: process.env.VITE_API_PROXY_TARGET || 'http://localhost:8000',
              },
            },
            ...(otpEnabled
              ? [
                  {
                    // Vite 8.4+ refuses a second dev server per project unless told to;
                    // this lane runs beside the :3000 one on purpose.
                    command: 'pnpm dev --host --port 3100 --bypass-lock',
                    url: otpBaseURL,
                    reuseExistingServer: !process.env.CI,
                    timeout: 120_000,
                    // Deliberately NO auth env: the mode is injected per page as
                    // window.__DATAQ_CONFIG__, which is what production does.
                    env: {
                      // 127.0.0.1, not `localhost`: the stack script binds uvicorn to
                      // the v4 loopback, and `localhost` resolves to ::1 first on
                      // hosts with IPv6 in /etc/hosts. Node's happy-eyeballs would
                      // usually recover, but "usually" is not what a CI lane wants.
                      VITE_API_PROXY_TARGET:
                        process.env.E2E_OTP_API_TARGET || 'http://127.0.0.1:8100',
                    },
                  },
                ]
              : []),
          ],
});
