# Contributing to DataQ

Working agreements for everyone, human or AI, who changes this repo. Where a deadline and a
rule conflict, the rule wins. Rules are cited by number across the repo (`rule 40`,
`working-agreement #3`), so numbers never change: a retired rule keeps its number.

---

## A. Change discipline

1. **One functionality per commit and per PR.** Each is reviewable on its own.

   **1a. Every functional change ships with tests.** CI's coverage gate (≥ 80 %, backend and
   frontend) blocks merge.
   **1b. Docs change in the same PR** when the change is user-facing or architectural:
   CLAUDE.md, an ADR, this file or the published docs, whichever applies.
   **1c. Every PR gets an agentic review before merge.** Run `/code-review` (not an inline
   self-review) and post the findings as inline comments (`/code-review --comment`). Fix them
   in the PR or file them (rule 3).

2. **Exercise the change locally before starting the next one.** Compiling is not testing:
   run the affected code path.

3. **Defects get a GitHub issue first.** `gh issue create`; the fixing PR says `Fixes #N`
   (repeat the keyword for each issue — GitHub closes only the first of a comma list).
   Findings deferred out of a review are filed the same way.

   **3a. "Pre-existing" is not a disposition.** DataQ is in production, so a defect older than
   your change is live for users now. Every finding ends **fixed** or **filed**: never "noted
   in a reply", "documented in a docstring" or "out of scope". Concluding that something is not
   a defect is a valid outcome; record the evidence so nobody re-examines it.

4. **Tests live beside what they cover** (`backend/tests/`, `frontend/tests/`).

   **4a. Test failure modes, not just the happy path.** Line coverage measures lines, not
   input space.
   - **Hostile input for data-ingesting code.** Any function that processes external data is
     swept with the battery in [`backend/tests/support/adversarial.py`](backend/tests/support/adversarial.py)
     (mixed types, unhashable cells, NaN/Inf, bytes, empty, numpy and pyarrow backends). The
     contract: never raise, emit plain JSON (`assert_json_safe`).
   - **Don't mock the seam under test.** Exercise the real path, or at least assert the error
     mapping, for negative cases.
   - **An independent lens on negative paths.** Tests written beside the code share its blind
     spots; have `/code-review` or a second pass scrutinise the failure-mode tests.
   - **Values from a driver are tested in the shape the driver returns**, not the shape our
     model expects. Only a live run is evidence (the `driver-boundary-guard` agent).
   - **Prove a regression test can fail.** Run it against the unfixed code, especially for
     ordering, concurrency and stale state (the `regression-mutation-verifier` agent).
   - **The test suite is blind to privileges and commits.** It runs as a superuser inside one
     shared transaction. A rule the database enforces (a `REVOKE`, a constraint, "did it
     commit?") is tested as the application's role on the real-DB harnesses. Assert row order
     only on a column the test sets.
   - **Read the skip count, not just the failures.** A run without the database (a worktree
     with no `.env`) skips thousands of tests and still exits green. One test run per database
     at a time; the parallel run gives each worker its own.
   - **Mutation spikes** on critical pure modules find covered-but-unasserted logic. Manual,
     not a CI gate. Backend: `mutmut` 3.x, pinned in its own
     `mutation` dependency group (`uv sync --group mutation`; `uv sync` leaves it out, so it
     stays off CI's installs, though the audit covers it); configure `[tool.mutmut]` in `pyproject.toml` for the one module, then
     `mutmut run`, `mutmut results`, `mutmut show <name>` from the repo root. A mutated type
     annotation or an unasserted string is an equivalent mutant, not a gap. Frontend: Stryker
     via `frontend/mutation/run.sh [--mutate '<glob>']`, installed ad hoc and kept out of
     `package.json` ([`frontend/mutation/README.md`](frontend/mutation/README.md)).

   **4b. Accessibility has an automated floor, ratcheted.** `serious` and `critical` axe-core
   violations are checked on every PR:
   - **Playwright** (`frontend/e2e/a11y.spec.ts`, `frontend/e2e-otp/a11y.spec.ts`) scans every
     route once per theme against the seeded stack, after the page settles
     (`frontend/scripts/a11y/settle.ts`). A route added to `App.tsx` or
     `pages/admin/routes.tsx` is added to the spec in the same PR:
     `frontend/tests/a11y/scanCoverage.test.ts` fails otherwise, and
     `tests/utils/pageTitle.test.ts` does the same for its document title.
   - **Vitest** (`frontend/tests/a11y/components.a11y.test.tsx`) runs `axe-core` directly on
     jsdom over the main forms and tables. Not `vitest-axe`: a single-maintainer fork that fails
     rule 40's supply-chain bar. `frontend/tests/a11y/tokens.test.ts` holds token colours axe
     cannot see to the WCAG ratios.
   - **Keyboard** operation is `frontend/e2e/keyboard.spec.ts`; a new click-to-navigate row
     or card gets a case there.
   - Both lanes fail only on a violation missing from `frontend/a11y-baseline.json`. Regenerate
     it deliberately with `pnpm a11y:baseline` (it needs the same stack as `pnpm e2e` and
     `pnpm e2e:otp`; shared logic in `frontend/scripts/a11y/ratchet.ts`) and say why in the PR;
     never hand-edit it.
   - A clean scan is a floor: axe sees only what is rendered. Check overlays, custom widgets
     and what a screen reader announces in the browser's accessibility tree.

   **4c. Performance has a baseline and a budget** (`backend/scripts/perf_baseline.py`,
   committed baseline `backend/scripts/perf/baseline.json`, readable table in
   [`docs/site/architecture/perf-baseline.md`](docs/site/architecture/perf-baseline.md)). Each
   case drives the real code path in a fresh subprocess.
   ```bash
   export PERF_DATABASE_URL=postgresql+psycopg2://<user>:<pw>@localhost:5432/dataq_perf  # scratch DB only
   uv run python -m backend.scripts.perf_baseline create-db   # then: cd backend && alembic upgrade head
   uv run python -m backend.scripts.perf_baseline list        # the case matrix
   uv run python -m backend.scripts.perf_baseline run --tag full --repeat 5 --out /tmp/perf.json
   uv run python -m backend.scripts.perf_baseline check       # the budget CI runs
   ```
   - **Only deterministic numbers gate.** `exact` for the work a case does (rows read, checks
     evaluated; doing less fails too) and `strict` for its cost (statements per read — the N+1
     tripwire — and store calls). Peak RSS is a 20 % band in manual runs; wall clock is
     reported, never gated.
   - The fast subset runs inside CI's backend test job; the full matrix is manual. A tier that
     cannot run is reported `not_measured` with a reason, never omitted.
   - Re-baseline deliberately (`run --tag ci --repeat 5 --out backend/scripts/perf/baseline.json`)
     and say in the PR why the number moved.

5. **Definition of done:** one functionality (1) · tests (1a) · docs (1b) · exercised locally
   (2) · `/code-review` run, findings fixed or filed (1c, 3) · CI green (13–17) ·
   squash-merged (9) · `docs/progress.md` updated if the PR implements a tracked item.

---

## B. Git workflow

6. **Trunk-based.** Short-lived branches off a freshly pulled `main`; no `develop` or release
   branches.
7. **Branch names:** `feature/<desc>`, `fix/issue-<N>-<desc>`, `chore/<desc>`, `docs/<desc>`.
8. **`main` is protected** (the `main protection` ruleset): PR, required checks green, review
   threads resolved, linear history, no force-push. The ruleset does not require the branch to
   be up to date, so do it yourself: merge `origin/main` in after another PR lands and let CI
   re-run (never rebase and force-push). Approvals are 0 while there is one contributor; set
   ≥ 1 before onboarding a second.
9. **Squash-merge only.**

   **9a. Dependent PRs are stacked.** When PRs build on each other (feature → docs, backend →
   UI, migration → the code that uses it), cut each branch from the previous one and open it
   with `gh pr create --base <parent-branch>`; each body names its neighbours (`Stacked on #A`).
   Every PR gets its own review and CI. Merge bottom-up with
   `gh pr merge --squash --delete-branch` (GitHub retargets the next PR to `main`), then merge
   `origin/main` into the next branch, keep the branch's side of any conflict, check that
   `git diff origin/main...HEAD --stat` lists only its own files, and push normally.

10. **Conventional commits** for PR titles and squash messages:
    `<type>(<optional scope>): <imperative summary>`, type one of `feat`, `fix`, `chore`,
    `docs`, `test`, `refactor`, `ci`.
11. **The PR template** (`.github/pull_request_template.md`) is the merge checklist; its
    *Standards for new code* section covers rules 44–45.
12. **`CODEOWNERS`** routes reviews per area.

---

## C. CI quality gates

Every check runs on every PR and blocks merge.

13. **Python:** Ruff → Black `--check` → mypy → Bandit → pytest (parallel, coverage-gated).
14. **Frontend:** ESLint → Prettier `--check` → `tsc` → Vitest (coverage-gated), plus the
    Playwright E2E lanes and the static demo build.
15. **Secret scanning:** betterleaks, in pre-commit and in CI.

    **15a. No personal or live-infrastructure identifiers** (`scripts/check-identifiers.py`,
    pre-commit and CI). The repo is public and an identifier, unlike a secret, cannot be
    rotated. Blocked: personal emails, cloud resource hostnames (Postgres, Key Vault, Storage,
    Container Apps, CloudFront), Databricks workspace ids, Snowflake locators and hosts, AWS
    account ids. Use a placeholder (`<angle-bracket>`, `acme…`, `example.com`). A value that
    must stay takes `identifier-ok: <reason>` on its line or the one above; deployment values
    go in gitignored config (`shared_pg_server_name` in `deploy/terraform/azure/variables.tf`
    is the example).

    **15b. Location decides publication** (`scripts/check-docs-publication.py`). A page
    publishes if and only if it is under `docs/site/` (the mkdocs `docs_dir`) and in `nav` or
    the script's `PUBLISHED_UNLINKED` list. Internal docs stay directly under `docs/`. The
    hook refuses an `exclude_docs` block.

    **15c. Frontend UI text never cites an ADR, issue or PR number**
    (`scripts/check-frontend-no-ticket-refs.py`, pre-commit and CI). It scans
    `frontend/src/**/*.ts(x)` outside comments, `console.*` and `data-testid`, and flags a
    reference in parentheses. An exception takes `frontend-ui-ok: <reason>`.

16. **SAST:** Bandit and CodeQL. A suppression comment carries its test id and nothing else
    (the reason goes on the line above; never write the `nosec`/`noqa` tokens in prose).
    Judge a suppression by the gate's exit code — `bandit -c pyproject.toml -r backend/app/`
    must exit 0 — not by its "no failed test" warnings, which bandit prints for every line of a
    multi-line node.
17. **Dependency CVEs:** `pip-audit` over every version `uv.lock` pins (all groups, via
    `uv export`), `packages/dataq-client/requirements-dev.txt` and the client generator's own
    environment (`packages/dataq-client/generator.txt`, resolved as of `DEPENDENCIES_AS_OF` in
    `scripts/generate-dataq-client.py`: move that date to take a fix), and
    `node scripts/audit_bulk.cjs --audit-level=high` in `frontend/` (npm's bulk advisory endpoint; the legacy one behind
    `pnpm audit` is retired), plus Dependabot version and security updates. An advisory
    with no fixed release is accepted only by the owner. It is ignored by ID in the CI step,
    with a comment naming its tracking issue and why DataQ is or isn't exposed. The
    ignore goes when the fix ships.

---

## D. Tooling

18. **Python environment: uv** (ADR 0054). `uv sync` builds the worktree's `.venv` from `uv.lock`
    (`scripts/setup.sh` runs it); CI and the image run `uv sync --locked` on the same lock. Not
    conda, poetry or pip-tools.
19. **Black** formats Python (`pyproject.toml`).
20. **Ruff** lints Python, including import order (`pyproject.toml`).
21. **mypy, strict** (`pyproject.toml`). Python dependencies have one source of truth:
    `pyproject.toml`, whose `[project]` dependencies are the runtime and whose dependency groups
    are `typecheck` (typed deps mypy needs), `tooling` (Black, Ruff, mypy, Bandit, pre-commit),
    `test`, `dev` (those three), `docs` and `mutation`. A new typed runtime import is pinned in
    the dependencies and in `typecheck`. Change a pin there and run `uv lock`; commit both
    files (`--locked` fails a PR that changes only one). The pre-commit ruff/black/mypy hooks
    are `language: system` and carry no versions; `scripts/run-pinned-tool.py` refuses to run
    one whose installed version differs from the lock.
22. **pnpm** for the frontend.
23. **Prettier** formats the frontend (`frontend/.prettierrc`).
24. **ESLint** with TypeScript rules (`frontend/eslint.config.cjs`).
25. **12-factor config.** Environment-specific values come from env vars: Pydantic Settings in
    `backend/app/core/config.py`, `VITE_*` in the frontend. No environment-specific branches in
    code.

---

## E. Observability and errors

26. **Structured logs:** structlog, JSON, with a `request_id` carried from FastAPI through
    Celery to GX (`backend/app/core/logging.py`).
27. **PII and secrets are redacted at the logger**, not at call sites. A dependency's own log
    line can leak a token as easily as ours.
28. **One error shape** for every API response (`backend/app/core/errors.py`):
    `{ "error": { "code": "SNAKE_CASE_CODE", "message": "…", "detail": {} } }`.
29. **Traces, logs and exceptions go through the OpenTelemetry seam** (`core/otel.py`,
    `core/tracing.py`), exported to Application Insights, X-Ray/CloudWatch or any OTLP
    collector. Unhandled exceptions are captured by middleware in `backend/app/main.py`.

---

## F. Database and migrations

30. **Migrations are backward-compatible.** The running code must work on the new schema, so a
    column is never dropped in the PR that stops using it: PR A changes the schema, PR B (after
    it is deployed) changes the code.
31. **A migration PR states its rollback plan** and has been run `alembic upgrade head` and
    `alembic downgrade -1` locally. Generate revision ids and check them against the existing
    set; they have collided before.

    **31a. Every release states its rollback line**, in the GitHub Release and the changelog's
    release section: `Rollback: previous images on this schema — yes | no · DB restore needed —
    yes | no · downgrade target <previous head>`. Rule 30 makes "yes / no" the norm, and CI
    tests the downgrade from the previous tag on every change
    (`python -m backend.scripts.upgrade_path`). A release that breaks either half says so in a
    `changelog.d/<issue>.breaking.md` fragment, and its migration docstring says what a
    downgrade loses. Operator runbook: `docs/site/operate/backup-restore-upgrade.md`; the
    release checklist in `deploy/README.md` has the step.

32. **Read-modify-write is only as safe as its constraint.** A "read state → compute next →
    write" sequence is guarded by a unique constraint (catch the `IntegrityError` and return
    **409**) or a row lock (`SELECT … FOR UPDATE`, `SKIP LOCKED` for queues). `get_db` rolls
    back on any exception so a failed transaction never reaches the next request.

---

## G. Documentation and decisions

33. **ADRs in `docs/site/adr/`** for every significant decision: one or two pages, from the
    template in `docs/site/adr/README.md` or the `/adr-create` skill. The index there is the
    only list of ADRs.
34. **The architecture diagrams** (`docs/site/architecture/overview.md`, Mermaid) change in the
    same PR as a new component, datasource, integration or table; the ER diagram has a CI drift
    guard. In sequence diagrams `#` starts an entity escape and `;` ends a statement, so write an
    issue reference as `#35;NNN` and look at the rendered diagram, not just the linter.
35. **`scripts/setup.sh`** takes a fresh clone to a working environment in one command.

---

## H. Security

36. **Weekly quick scan:** Dependabot alerts and the CI audits, the secret scan, an OWASP
    top-10 look at new endpoints, and the secret store's access log (the `/security-scan`
    skill). After `pnpm install`, `python scripts/check-pnpm-overrides.py --resolve` names the
    `pnpm.overrides` entries no dependent's range still needs. Those are candidates: a stale floor
    passes that check, so relock without the entry and remove it only if `pnpm audit` stays
    clean. Keep `frontend/pnpm-overrides.json` in step (CI checks it).
37. **A full security review before each release**, including public exposure of
    `/api/v1/orchestration/events/*` and `/mcp`.
38. **Vulnerabilities are reported privately** through
    [GitHub Security Advisories](https://github.com/TheurgicDuke771/DataQ/security/advisories/new),
    never as public issues ([SECURITY.md](.github/SECURITY.md)).
39. **Quarterly MCP supply-chain audit.** For each client-side server in `.mcp.json`, check
    that the package is not deprecated, yanked or transferred (`npm view <pkg> maintainers time`)
    before bumping its pinned major. Treat a publisher change like a compromised dependency.
40. **Dependency licences** ([ADR 0031](docs/site/adr/0031-oss-byol-distribution-licensing.md)).
    DataQ ships MIT: no strong-copyleft or source-available dependency (GPL, AGPL, SSPL,
    BUSL/Elastic, Commons-Clause) without an ADR-level exception. Weak copyleft (LGPL, MPL, EPL)
    is fine with notices. `scripts/check-licenses.py` enforces the allowlist in pre-commit and
    CI; re-run the full sweep with the rule-39 audit and before a release.
41. **Published docs never cite issue or PR numbers** (no `#NNNN`, no `/issues/` or `/pull/`
    links) and never link internal files (`README.md`, `CONTRIBUTING.md`, `CLAUDE.md`,
    anything else under `docs/` outside `docs/site/`) — describe the behaviour instead
    (`scripts/check-docs-references.py`). Guides link an ADR only when the ADR answers the
    reader's question. ADRs may cite other ADRs, but keep PR references out of them.
42. **Stable surfaces follow the API compatibility policy**
    (`docs/site/reference/api-compatibility.md`): the REST API, MCP tools, the suite document
    and `dataq-client` with its CLI. Additive changes need nothing; a breaking change is
    announced under **Breaking**, deprecated for at least one minor release first (security
    fixes excepted), and a suite-document shape change bumps its `version` while the previous
    one stays importable for a minor release. The PR says which kind of change it makes.
43. **Changelog entries are fragments.** A PR adds `changelog.d/<issue>.<section>.md`
    (`<issue>-<n>` for a second entry; section `breaking | security | added | changed | fixed`;
    the body is one bullet with a bold lead phrase and no ticket numbers) and never edits
    `docs/site/reference/changelog.md`. The docs build lists fragments under **Unreleased**
    (`docs/hooks/changelog_fragments.py`); at release,
    `python scripts/changelog.py assemble --version X.Y.Z --date YYYY-MM-DD` moves them into the
    release section (the release checklist in `deploy/README.md`). CI fails a PR that touches a
    user-facing path — `backend/app/`, `frontend/src/`, `packages/`, `integrations/`, `deploy/`,
    `docs/site/{guides,get-started,reference}/` — without a fragment unless it has the
    `no-changelog` label (Dependabot is exempt). Grammar: `changelog.d/README.md`.
44. **New code meets the standards in force.** Open debt is fixed on its own schedule, but a
    PR adds none. In UI: keyboard-operable controls, dialogs and drawers that take and return
    focus, an accessible name on every control, a live region for status that changes in
    place, a text or table alternative for every chart, theme tokens in both themes, a
    `keyboard.spec.ts` case for a new click-to-navigate row, all checked in the accessibility
    tree. Elsewhere the existing bars apply without exception: MCP tools state their blind
    spots (`mcp-honesty-reviewer` on any `backend/app/mcp/server.py` change), migrations follow
    rules 30–31 (`migration-safety`), dependencies pass rule 40, published docs follow rule 41,
    driver values follow rule 4a, secrets and PII follow rules 15, 15a and 27. A standard the
    PR cannot meet is named in the PR with its filed issue.
45. **Interfaces use their open standard**, and the check that enforces it stays green.
    - **OpenAPI:** every operation has a summary and a typed success response
      (`backend/tests/api/test_openapi_contract.py`); downloads declare their media types;
      `docs/site/reference/openapi.json` and the generated `dataq-client` are regenerated in
      the same PR (both drift-checked).
    - **OpenTelemetry:** telemetry goes through the OTel SDK and OTLP from `core/otel.py`, the
      only place a vendor exporter lives; attributes follow the semantic conventions, DataQ's
      own under `dataq.*`; usage events use the closed vocabulary in
      `core/usage_telemetry.py` (`backend/tests/core/test_open_standard_seams.py`).
    - **OpenLineage** run events, built in `backend/app/lineage/`.
    - **ODCS v3** for data contracts, DataQ fields in its custom properties.
    - **OIDC** for sign-in, **SPDX** for the SBOM, **Vault KV v2** for the secret store,
      conventional commits and rule 42 for versioning.
    - A new interface with no fitting standard says so in its ADR.

---

## Planning

- A weekly milestone holds its planned rows. Unplanned work that ships that week goes to the
  backlog milestone.
- Update `docs/progress.md` when an item closes, not at the end of the week.
- Every issue gets labels and a milestone; every PR gets a milestone.

---

## Module boundaries and naming

### Backend (`backend/app/`)

| Package | Responsibility |
|---|---|
| `api/v1/` | FastAPI routers: validation and HTTP mapping, no business logic |
| `services/` | Business logic |
| `orchestration/` | `OrchestrationProvider` and the ADF, Airflow and dbt implementations |
| `datasources/` | `ConnectionAdapter` + `CheckRunner` per type; the engine-generic SQL base (ADR 0045) |
| `alerting/` | `ResultPublisher` channels, routing, dedup, suppression |
| `contracts/` | ODCS data-contract import, export and translation (ADR 0052) |
| `lineage/` | Lineage pull and the OpenLineage emitter (ADR 0034) |
| `llm/` | The `LLMProvider` seam (ADR 0042) |
| `mcp/` | The FastMCP tools (ADR 0008) |
| `worker/` | The Celery app and tasks |
| `db/` | SQLAlchemy models and sessions |
| `core/` | Config, logging, errors, auth, OTel: imported by every layer |

Files and functions `snake_case`, classes `PascalCase`, constants `UPPER_SNAKE_CASE`. Imports
are absolute from `backend.app`. Services are synchronous SQLAlchemy; Celery runs the long
work.

### Frontend (`frontend/src/`)

| Path | Responsibility |
|---|---|
| `pages/` | Route-level components |
| `components/` | Reusable UI |
| `api/` | Axios client, one module per resource |
| `auth/` | OIDC, OTP and bypass sign-in, `MeProvider`, role gating |
| `hooks/` | React hooks |
| `utils/` | Helpers |

Components `PascalCase.tsx`, hooks `useXxx.ts`, utilities `camelCase.ts`.

---

## Local development

```bash
./scripts/setup.sh             # once: .venv (uv sync), pre-commit hooks, .env files, images, migrations, seed data
source .venv/bin/activate      # or prefix commands with `uv run`
docker compose up              # Postgres, Redis, OpenBao, Mailpit, api, worker, beat, frontend, Marquez, Jaeger, demo warehouse

uvicorn backend.app.main:app --reload    # backend alone, from the repo root
cd frontend && pnpm dev                  # frontend alone

pytest                         # backend tests (config and coverage gate in pyproject.toml)
cd frontend && pnpm test       # frontend tests
pre-commit run --all-files
pre-commit install --install-hooks       # after a hook change, on an existing clone
./scripts/reset_dev_db.sh      # drop, re-migrate and re-seed a drifted dev database
```

### Developer bypass (contributors only)

The local stack signs you in with an emailed code. For working on DataQ itself there is a
no-sign-in mode in which every request is one fixed admin user (`dev-bypass@dataq.local`). It
is off by default, never a fallback, absent from the published docs, and the api refuses to
start with it beside a real sign-in mode or outside `ENVIRONMENT=dev`.

```bash
# compose stack — root .env
DATAQ_SIGNIN_EMAIL=
DATAQ_DEV_BYPASS=true
# prebuilt-image stack — the frontend needs the matching mode too
DATAQ_SIGNIN_EMAIL= DATAQ_DEV_BYPASS=true DATAQ_AUTH_MODE=bypass DATAQ_ENVIRONMENT=dev docker compose -f docker-compose.ghcr.yml up
# host-side uvicorn — .env.app
AUTH_DEV_BYPASS=true
```

`setup.sh` honours `DATAQ_DEV_BYPASS=true` from the environment and writes both files. CI's
browser E2E lane runs in this mode.
