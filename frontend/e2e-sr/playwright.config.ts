import { withGuidepup } from '@guidepup/playwright';
import { devices } from '@playwright/test';

// Real screen readers, driven by Guidepup: NVDA on Windows, VoiceOver on macOS and Orca on
// Linux, whichever the machine has. Run by the weekly CI lane and `orca/run.sh`, never by
// `pnpm e2e`; see README.md.
export default withGuidepup({
  testDir: '.',
  outputDir: '../test-results/screen-readers',
  reportSlowTests: null,
  timeout: 4 * 60 * 1000,
  // Guidepup's own VoiceOver setting: on a hosted macOS runner VoiceOver sometimes fails to
  // start (an osascript time-out) or to find the window's web content, twice in a row.
  retries: process.env.CI ? 2 : 0,
  workers: 1,
  reporter: [['line'], ['html', { open: 'never', outputFolder: '../playwright-report-sr' }]],
  // The browsers Guidepup can put a reader in front of: Chrome for Testing, Playwright's
  // Firefox and Playwright's WebKit (Safari's engine). CI picks one per job with --project.
  projects: [
    {
      name: 'chromium',
      use: {
        ...devices['Desktop Chrome'],
        headless: false,
        // Chromium turns its accessibility tree on only if a reader is running when it starts,
        // and the browser starts before the first test's reader does.
        launchOptions: { args: ['--force-renderer-accessibility'] },
      },
    },
    { name: 'firefox', use: { ...devices['Desktop Firefox'], headless: false } },
    { name: 'webkit', use: { ...devices['Desktop Safari'], headless: false } },
  ],
  // SR_SERVE picks what CI serves: the built demo, or the dev server in front of a running API.
  // Unset, the app is already running at SR_BASE_URL.
  webServer:
    process.env.SR_SERVE === 'demo'
      ? {
          command: 'node e2e-demo/pages-server.mjs',
          url: 'http://127.0.0.1:4173/DataQ/demo/',
          cwd: '..',
        }
      : process.env.SR_SERVE === 'dev'
        ? {
            command: 'pnpm dev --host 127.0.0.1 --port 3000 --strictPort',
            url: 'http://127.0.0.1:3000/',
            cwd: '..',
            // The CI stack signs in by dev-bypass, as the e2e lane's dev server does.
            env: { VITE_AUTH_DEV_BYPASS: 'true' },
          }
        : undefined,
});
