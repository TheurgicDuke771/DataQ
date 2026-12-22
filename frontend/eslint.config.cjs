// ESLint flat config (eslint.config.js equivalent in CJS for compat with older tooling)
const js = require('@eslint/js');
const globals = require('globals');
const reactHooks = require('eslint-plugin-react-hooks');
// 0.5.x ships as an ESM module; the CJS require returns an interop wrapper, so
// reach the plugin (with .rules/.configs) via .default.
const reactRefresh = require('eslint-plugin-react-refresh').default;
const tseslint = require('typescript-eslint');
const prettierConfig = require('eslint-config-prettier');

const USER_EVENT_MESSAGE =
  "Use setupUser() from tests/support/user: it drops user-event's keystroke delay.";

module.exports = tseslint.config(
  {
    ignores: ['dist', 'dist-demo', 'coverage', 'node_modules', 'playwright-report', 'test-results'],
  },
  {
    extends: [js.configs.recommended, ...tseslint.configs.strict, prettierConfig],
    files: ['**/*.{ts,tsx}'],
    languageOptions: {
      ecmaVersion: 2022,
      globals: globals.browser,
      // Type-aware linting (needed for no-deprecated below, #1310): antd's own
      // .d.ts files mark retired props with @deprecated JSDoc, and this rule
      // reads that through the type checker — a plain syntax rule can't see it.
      parserOptions: {
        projectService: true,
        tsconfigRootDir: __dirname,
      },
    },
    plugins: {
      'react-hooks': reactHooks,
      'react-refresh': reactRefresh,
    },
    rules: {
      ...reactHooks.configs.recommended.rules,
      'react-refresh/only-export-components': ['warn', { allowConstantExport: true }],
      '@typescript-eslint/no-unused-vars': ['error', { argsIgnorePattern: '^_' }],
      '@typescript-eslint/explicit-function-return-type': 'off', // too noisy for React components
      '@typescript-eslint/no-explicit-any': 'error',
      // #1310: PR #516 (2026-07-01) swept every deprecated antd v6 prop once,
      // and #1275/#1308 (2026-08-12) found the same pattern reintroduced —
      // nothing was catching it going forward. This flags any @deprecated
      // symbol (antd props included) at lint time instead of a manual QA pass.
      '@typescript-eslint/no-deprecated': 'error',
    },
  },
  {
    files: ['**/*.test.{ts,tsx}', '**/*.spec.{ts,tsx}'],
    rules: {
      '@typescript-eslint/no-explicit-any': 'off', // relax in tests
    },
  },
  {
    // user-event's default per-keystroke timer costs seconds per antd form test.
    files: ['tests/**/*.{ts,tsx}'],
    ignores: ['tests/support/user.ts'],
    rules: {
      'no-restricted-imports': [
        'error',
        {
          paths: [{ name: '@testing-library/user-event', message: USER_EVENT_MESSAGE }],
          patterns: [{ group: ['@testing-library/user-event/*'], message: USER_EVENT_MESSAGE }],
        },
      ],
      // The ways in that no-restricted-imports does not see: import(), require(),
      // vi.importActual() and vi.mock().
      'no-restricted-syntax': [
        'error',
        {
          selector: 'ImportExpression[source.value=/^@testing-library\\/user-event/]',
          message: USER_EVENT_MESSAGE,
        },
        {
          selector: 'CallExpression[arguments.0.value=/^@testing-library\\/user-event/]',
          message: USER_EVENT_MESSAGE,
        },
      ],
    },
  },
  {
    // Playwright config + E2E specs run under Node (process.env, etc.), not the
    // browser, so give them Node globals.
    files: [
      'playwright.config.ts',
      'e2e/**/*.ts',
      'e2e-otp/**/*.ts',
      'e2e-live/**/*.ts',
      'e2e-docs/**/*.ts',
      'e2e-demo/**/*.ts',
      'e2e-sr/**/*.ts',
    ],
    languageOptions: {
      globals: globals.node,
    },
    rules: {
      // Playwright's fixture callbacks take a parameter conventionally named
      // `use`, and calling it is how a fixture hands its value to the test. The
      // react-hooks plugin sees `use(...)` and thinks it is React 19's `use()`
      // hook. There is no React in these files at all.
      'react-hooks/rules-of-hooks': 'off',
    },
  },
  {
    // e2e-otp/ and e2e-live/ aren't in tsconfig.json's `include` (only e2e/
    // is), so the type-aware parserOptions.projectService set above can't
    // resolve them into a TS project. Fall back to syntax-only parsing and
    // drop the type-aware rule for just these two dirs, rather than erroring
    // on every file in both.
    files: ['e2e-otp/**/*.ts', 'e2e-live/**/*.ts', 'e2e-docs/**/*.ts', 'scripts/**/*.mts'],
    languageOptions: {
      parserOptions: {
        projectService: false,
        project: false,
      },
    },
    rules: {
      '@typescript-eslint/no-deprecated': 'off',
    },
  },
  {
    // #2466: every dialog opens with a fade, not antd's zoom. A Select inside a zooming
    // modal sizes its dropdown from the half-scaled trigger and opens as a sliver. These
    // files are where the fade (and, for Popconfirm, keyboard focus #1672) is applied;
    // everything else goes through them.
    files: ['src/**/*.{ts,tsx}'],
    ignores: [
      'src/components/shared/Dropdown.tsx',
      'src/components/shared/Drawer.tsx',
      'src/components/shared/Modal.tsx',
      'src/components/shared/Card.tsx',
      'src/components/shared/Popconfirm.tsx',
      'src/components/shared/icons.tsx',
      'src/hooks/useAppModal.ts',
    ],
    rules: {
      'no-restricted-imports': [
        'error',
        {
          paths: [
            {
              name: '@ant-design/icons',
              message:
                "Use icons from 'components/shared/icons' (hidden from screen readers unless named).",
            },
            {
              name: 'antd',
              importNames: ['Modal'],
              message:
                "Use Modal from 'components/shared/Modal' (fades instead of zooming, #2466).",
            },
            {
              name: 'antd',
              importNames: ['Dropdown'],
              message:
                "Use Dropdown from 'components/shared/Dropdown' (focus returns to its trigger).",
            },
            {
              name: 'antd',
              importNames: ['Drawer'],
              message:
                "Use Drawer from 'components/shared/Drawer' (focus starts inside its dialog).",
            },
            {
              name: 'antd',
              importNames: ['Card'],
              message: "Use Card from 'components/shared/Card' (its title is a heading).",
            },
            {
              name: 'antd',
              importNames: ['Popconfirm'],
              message:
                "Use Popconfirm from 'components/shared/Popconfirm' (keyboard focus, #1672).",
            },
          ],
          patterns: [
            {
              group: ['@ant-design/icons/*'],
              message:
                "Use icons from 'components/shared/icons' (hidden from screen readers unless named).",
            },
            {
              group: ['antd/es/modal', 'antd/es/modal/*', 'antd/lib/modal', 'antd/lib/modal/*'],
              message:
                "Use Modal from 'components/shared/Modal' (fades instead of zooming, #2466).",
            },
            {
              group: [
                'antd/es/dropdown',
                'antd/es/dropdown/*',
                'antd/lib/dropdown',
                'antd/lib/dropdown/*',
              ],
              message:
                "Use Dropdown from 'components/shared/Dropdown' (focus returns to its trigger).",
            },
            {
              group: [
                'antd/es/popconfirm',
                'antd/es/popconfirm/*',
                'antd/lib/popconfirm',
                'antd/lib/popconfirm/*',
              ],
              message:
                "Use Popconfirm from 'components/shared/Popconfirm' (keyboard focus, #1672).",
            },
          ],
        },
      ],
      'no-restricted-syntax': [
        'error',
        {
          // Any `X.useApp()` (App or an alias like AntApp), destructured or chained. A
          // `const app = X.useApp(); app.modal` split needs type information to catch.
          selector:
            "VariableDeclarator[init.callee.property.name='useApp'] > ObjectPattern > Property[key.name='modal']",
          message:
            'Use useAppModal() instead of App.useApp().modal (fades instead of zooming, #2466).',
        },
        {
          selector: "MemberExpression[property.name='modal'][object.callee.property.name='useApp']",
          message:
            'Use useAppModal() instead of App.useApp().modal (fades instead of zooming, #2466).',
        },
        {
          // antd deprecates the row's index as `rowKey`'s second argument.
          selector:
            "JSXAttribute[name.name='rowKey'] > JSXExpressionContainer > :function[params.length>1]",
          message: "Key rows by position with positionKey() from 'utils/positionKey'.",
        },
      ],
    },
  },
);
