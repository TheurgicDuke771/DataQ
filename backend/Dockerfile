# DataQ backend image — serves both the FastAPI API and the Celery worker.

# ── Builder: install deps into an isolated venv ──────────────────────────────
FROM python:3.13-slim AS builder

# uv (ADR 0054) only in this stage, pinned by digest; it never reaches the runtime image.
COPY --from=ghcr.io/astral-sh/uv:0.13.13@sha256:b22461f453ec935bce4a4c3f81f6a0b108868936a28d19ba268187a561bb27af /uv /bin/uv

# Install into /opt/venv with the base image's Python, compiled, as real files (no cache links).
ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_PYTHON_DOWNLOADS=0 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_NO_CACHE=1

# build-essential covers any sdist-only transitive dep; it lives ONLY in this
# stage and never reaches the final image.
RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential \
    && rm -rf /var/lib/apt/lists/*

ENV PATH=/opt/venv/bin:$PATH

# The runtime dependencies exactly as uv.lock pins them. Only the project files are copied
# first, so this layer rebuilds when they change, not on every code change.
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project

# Licence gate + THIRD-PARTY-NOTICES over the venv just built (ADR 0031, CONTRIBUTING rule 40):
# a strong-copyleft, source-available or unknown licence fails the build here as well as in CI.
COPY scripts/check-licenses.py ./scripts/
COPY scripts/licenses ./scripts/licenses
RUN python scripts/check-licenses.py backend --no-dev --notices /THIRD-PARTY-NOTICES.md

# ── Runtime: slim base + the venv + app code ─────────────────────────────────
FROM python:3.13-slim AS runtime

# Link the GHCR package to this repo (shows under the repo's Packages and lets the repo's Actions
# GITHUB_TOKEN push to it — ADR 0023/0024).
LABEL org.opencontainers.image.source="https://github.com/TheurgicDuke771/DataQ"
LABEL org.opencontainers.image.description="DataQ backend (FastAPI API + Celery worker)"
LABEL org.opencontainers.image.licenses="MIT"

ENV PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /workspace

# The fully-built venv from the builder (no compilers / apt lists in this layer).
COPY --from=builder /opt/venv /opt/venv
# Bundled third-party licence notices (ADR 0031); also attached to each GitHub release.
COPY --from=builder /THIRD-PARTY-NOTICES.md /THIRD-PARTY-NOTICES.md

# Application code + tooling config (pyproject is imported for runtime config).
COPY pyproject.toml ./
COPY backend ./backend

# docs/site backs the `get_doc` MCP tool (#1626) — the whole published (public,
# GH-Pages-built) tree copies in for one source of truth, ~1.8MB; the curated
# allowlist actually served lives ONLY in `mcp/docs_catalog.py`, not here.
COPY docs/site ./docs/site

# Run as a dedicated non-root user (#1408): a future RCE through the parser/interpreter surface
# (custom SQL, flat-file content) lands in a privilege-constrained process instead of uid 0.
# /workspace and /opt/venv deliberately STAY root-owned and read-only to this user — the app writes
# nothing there (celery-beat's schedule shelve is pointed at the temp dir in celery_app.py for
# exactly this reason). --create-home because libraries treat $HOME as writable cache space (the
# Snowflake connector's OCSP cache, for one); the uid is >10000 so it can't collide with a host
# uid. Local dev: docker-compose bind-mounts ./backend over /workspace/backend, so a
# restrictive-umask checkout (no world-read) fails imports under uid 10001 — chmod the tree.
RUN useradd --create-home --uid 10001 dataq
USER 10001

EXPOSE 8000

# Default to the API; the worker overrides `command` (compose / Container App), and the migrate job
# runs `alembic upgrade head`. psycopg2-binary (a wheel) keeps the image apt-free.
CMD ["uvicorn", "backend.app.main:app", "--host", "0.0.0.0", "--port", "8000"]
