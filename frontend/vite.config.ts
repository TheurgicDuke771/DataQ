import { configDefaults, defineConfig } from 'vitest/config';
import react from '@vitejs/plugin-react';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const __dirname = dirname(fileURLToPath(import.meta.url));

// Proxy target for /api and /mcp. Defaults to localhost:8000 for host-side dev
// (`pnpm dev`); the docker-compose frontend service overrides it to the in-network
// api hostname (http://api:8000), since `localhost` inside the container is the
// frontend container itself.
const apiProxyTarget = process.env.VITE_API_PROXY_TARGET || 'http://localhost:8000';

export default defineConfig({
  plugins: [react()],
  // Always a literal, so every build but `pnpm demo:build` compiles the demo code away (#2419).
  define: {
    'import.meta.env.VITE_DEMO': JSON.stringify(process.env.VITE_DEMO ?? ''),
  },
  resolve: {
    alias: {
      '@': resolve(__dirname, 'src'),
    },
  },
  server: {
    port: 3000,
    proxy: {
      '/api': apiProxyTarget,
      '/mcp': apiProxyTarget,
    },
  },
  build: {
    rolldownOptions: {
      output: {
        // Split the heavy, rarely-changing vendors into their own long-cache
        // chunks so the app chunk stays small and an app change doesn't bust the
        // whole vendor bundle. Routes are additionally lazy-split (App.tsx).
        // One group with a `name(id)` function is what rolldown turns the old
        // `manualChunks(id)` into, so the chunks are unchanged.
        codeSplitting: {
          groups: [
            {
              debugName: 'vendor-split',
              name(id: string): string | null {
                if (!id.includes('node_modules')) return null;
                if (id.includes('/antd/') || id.includes('@ant-design/')) return 'antd';
                if (id.includes('@azure/')) return 'msal';
                // Monaco is huge (~4 MB) and only used by the custom-SQL editor — keep
                // it in its own chunk so the catch-all `vendor` doesn't pull it eagerly;
                // it's reached only via the React.lazy SqlEditorField (ADR 0019).
                if (id.includes('monaco-editor') || id.includes('@monaco-editor/')) return 'monaco';
                // recharts (+ its d3 deps) is only used by the dashboard chart widgets,
                // which live on lazy routes. Keep it out of the catch-all `vendor` chunk
                // (which loads eagerly) so it ships only when a chart route loads, like
                // monaco above (ADR 0022).
                if (
                  id.includes('/recharts/') ||
                  id.includes('/victory-vendor/') ||
                  id.includes('/d3-') ||
                  id.includes('/internmap/')
                ) {
                  return 'recharts';
                }
                if (
                  id.includes('/react/') ||
                  id.includes('/react-dom/') ||
                  id.includes('/react-router') ||
                  id.includes('/scheduler/')
                ) {
                  return 'react';
                }
                return 'vendor';
              },
            },
          ],
        },
      },
    },
  },
  test: {
    globals: true,
    environment: 'jsdom',
    // Slow shared CI runners push heavy antd page tests past the 5s
    // default (#573 class; two distinct tests flaked 2026-08-01 — #1123). A slow
    // runner is an environment property, not a per-test one, so the allowance is
    // CI-gated here; locally the 5s default stays so a genuinely hung test still
    // fails fast during development.
    testTimeout: process.env.CI ? 15_000 : 5_000,
    setupFiles: ['./tests/setup.ts'],
    // Playwright specs live in e2e/ + e2e-otp/ + e2e-live/ and run under
    // `pnpm e2e`, not Vitest — they import @playwright/test and drive a browser,
    // so keep Vitest out of them. (Miss one and it fails with Playwright's
    // "did not expect test() to be called here", which reads like a version
    // conflict and is really just the wrong runner.)
    exclude: [
      ...configDefaults.exclude,
      'e2e/**',
      'e2e-otp/**',
      'e2e-docs/**',
      'e2e-live/**',
      'e2e-demo/**',
      'e2e-sr/**',
      'dist-demo/**',
    ],
    coverage: {
      provider: 'v8',
      reporter: ['text', 'lcov'],
      // Count ALL of src, not just files the tests happen to import — otherwise
      // a new untested page silently doesn't lower the number and the threshold
      // gates nothing. main.tsx is the one exclusion: the DOM bootstrap can't
      // mount under the test runner (it *is* the thing that starts the app).
      // Consciously waived with it: the missing-#root throw and the bootstrap()
      // catch-fallback panel (its substantive callback logic,
      // completeSigninIfCallback, is covered in tests/auth/authClient.test.ts).
      include: ['src'],
      exclude: ['src/main.tsx'],
      thresholds: {
        // The 80% line gate (fails `pnpm test:coverage`, wired into CI since v1 W8).
        lines: 80,
      },
    },
  },
});
