"""Tests for the request_id middleware: validation + structured-log emission."""

import asyncio
import logging
from collections.abc import Callable, Iterator

import pytest
import redis
from fastapi.testclient import TestClient
from httpx2 import Response
from structlog.testing import capture_logs
from structlog.typing import EventDict

from backend.app import main as main_module
from backend.app.alerting.base import mark_already_logged
from backend.app.core.config import Settings
from backend.app.core.logging import _downgrade_already_logged_exceptions
from backend.app.main import REQUEST_ID_HEADER, app, docs_kwargs


@pytest.fixture
def client() -> Iterator[TestClient]:
    # FastAPI lifespan runs configure_logging(); avoid re-running it for tests
    # by entering the context manually under TestClient.
    with TestClient(app) as c:
        yield c


# ───────────────────────── X-Request-ID validation ─────────────────────────


def test_request_id_generated_when_caller_omits(client: TestClient) -> None:
    response = client.get("/healthz")
    rid = response.headers.get(REQUEST_ID_HEADER)
    assert rid is not None
    # uuid4().hex is 32 lowercase hex chars
    assert len(rid) == 32
    assert all(c in "0123456789abcdef" for c in rid)


def test_request_id_echoed_when_valid(client: TestClient) -> None:
    response = client.get("/healthz", headers={REQUEST_ID_HEADER: "trace-abc.123_XYZ"})
    assert response.headers[REQUEST_ID_HEADER] == "trace-abc.123_XYZ"


def test_request_id_replaced_when_too_long(client: TestClient) -> None:
    """Caller-supplied IDs over 64 chars are rejected (security audit #2)."""
    too_long = "a" * 65
    response = client.get("/healthz", headers={REQUEST_ID_HEADER: too_long})
    echoed = response.headers[REQUEST_ID_HEADER]
    assert echoed != too_long
    assert len(echoed) == 32  # fresh uuid


def test_request_id_replaced_on_bad_chars(client: TestClient) -> None:
    """Caller-supplied IDs containing whitespace or JSON-control chars are rejected."""
    for bad in ['inject"quote', "with space", "tab\there", "semi;colon"]:
        response = client.get("/healthz", headers={REQUEST_ID_HEADER: bad})
        echoed = response.headers[REQUEST_ID_HEADER]
        assert echoed != bad
        assert len(echoed) == 32


def test_request_id_replaced_on_empty(client: TestClient) -> None:
    response = client.get("/healthz", headers={REQUEST_ID_HEADER: ""})
    echoed = response.headers[REQUEST_ID_HEADER]
    assert len(echoed) == 32


# ───────────────────────── per-request structured log ─────────────────────────


def _request_events_from_caplog(records: list[logging.LogRecord]) -> list[dict[str, object]]:
    """Pick request-event records that structlog routed through stdlib logging."""
    out: list[dict[str, object]] = []
    for rec in records:
        # The structlog ProcessorFormatter wraps the original event_dict on rec.msg
        # (after processors run). We pull from rec.__dict__ to get the structured fields.
        evt = getattr(rec, "_record", None) or rec.__dict__.get("event_dict")
        if evt is None and isinstance(rec.msg, dict):
            evt = rec.msg
        if not isinstance(evt, dict):
            continue
        if evt.get("event") == "request":
            out.append(evt)
    return out


def test_per_request_log_emitted_on_success(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    """#51: every successful request emits one event=request structlog entry."""
    caplog.set_level(logging.INFO, logger="backend.app.main")
    client.get("/healthz", headers={REQUEST_ID_HEADER: "trace-1"})
    events = _request_events_from_caplog(caplog.records)
    assert len(events) == 1
    evt = events[0]
    assert evt["method"] == "GET"
    assert evt["path"] == "/healthz"
    assert evt["status"] == 200
    assert isinstance(evt["duration_ms"], int | float)
    assert evt["duration_ms"] >= 0
    assert evt["request_id"] == "trace-1"


def test_per_request_log_uses_generated_request_id_when_invalid(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    """Invalid X-Request-ID → generated UUID propagates into the request log."""
    caplog.set_level(logging.INFO, logger="backend.app.main")
    client.get("/healthz", headers={REQUEST_ID_HEADER: "with space"})
    events = _request_events_from_caplog(caplog.records)
    assert len(events) == 1
    rid = events[0]["request_id"]
    assert isinstance(rid, str)
    assert len(rid) == 32  # uuid4().hex, not the rejected "with space"


# ───────────────────────── prod-docs gate (#170) ─────────────────────────


def test_docs_enabled_in_dev_and_staging() -> None:
    for env in ("dev", "staging"):
        kw = docs_kwargs(Settings(_env_file=None, environment=env))
        assert kw == {
            "docs_url": "/docs",
            "redoc_url": "/redoc",
            "openapi_url": "/openapi.json",
        }


def test_docs_disabled_in_prod() -> None:
    kw = docs_kwargs(Settings(_env_file=None, environment="prod"))
    assert kw == {"docs_url": None, "redoc_url": None, "openapi_url": None}


def test_openapi_schema_served_in_test_env(client: TestClient) -> None:
    """The test env is non-prod, so the wired app exposes the schema + docs UI."""
    resp = client.get("/openapi.json")
    assert resp.status_code == 200
    resp = client.get("/docs")
    assert resp.status_code == 200


def test_every_api_endpoint_has_summary_and_tags() -> None:
    """Swagger-completeness guardrail (W7 hardening): every /api/* operation
    carries a `summary` and at least one `tag`, so Swagger/ReDoc stay navigable
    and self-describing. Fails loudly if a new endpoint omits them.
    """
    schema = app.openapi()
    http_methods = {"get", "post", "put", "patch", "delete"}
    missing: list[str] = []
    for path, operations in schema["paths"].items():
        if not path.startswith("/api/"):
            continue  # /healthz and the mounted /mcp app are out of scope
        for method, op in operations.items():
            if method not in http_methods:
                continue
            if not op.get("summary"):
                missing.append(f"{method.upper()} {path}: missing summary")
            if not op.get("tags"):
                missing.append(f"{method.upper()} {path}: missing tags")
    assert not missing, "endpoints missing Swagger metadata:\n" + "\n".join(missing)


def test_every_schema_has_a_unique_plain_name() -> None:
    """Two response models with one class name make FastAPI fall back to module-path schema names
    (`backend__app__api__v1__…`): an internal path in the public spec, and one the generated
    Python client cannot turn into a class, so it silently drops every model using it (#1829)."""
    names = app.openapi()["components"]["schemas"]
    assert not [name for name in names if "__" in name]


def test_every_operation_id_is_unique() -> None:
    """The operationId is the handler name and the generated client's function name (#1829); two
    handlers with one name would collide in both."""
    from collections import Counter

    ids = [
        operation["operationId"]
        for operations in app.openapi()["paths"].values()
        for operation in operations.values()
        if isinstance(operation, dict) and "operationId" in operation
    ]
    assert [name for name, count in Counter(ids).items() if count > 1] == []
    assert "trigger_suite_run" in ids


# ───────────────── readiness vs liveness (#748) ─────────────────
#
# The 2026-07-10 incident: a queued ACCESS EXCLUSIVE lock blocked every reader for
# ~25 minutes while `/healthz` stayed green the whole time, because it only proved
# the process was running. A health signal that cannot go red during a total read
# degradation is not a health signal.


def test_healthz_stays_up_when_the_database_is_down(client: TestClient) -> None:
    """Liveness must NOT depend on the database."""
    from backend.app.db.session import get_db

    def _broken_db() -> object:
        raise RuntimeError("database unreachable")

    app.dependency_overrides[get_db] = _broken_db
    try:
        response = client.get("/healthz")
    finally:
        app.dependency_overrides.pop(get_db, None)

    assert response.status_code == 200


def test_readyz_goes_red_when_the_database_cannot_be_read(client: TestClient) -> None:
    """The signal the incident lacked. 503, not 500: this is "not ready to serve",
    which is what a load balancer and an alert need to distinguish.
    """
    from backend.app.db.session import get_db

    statements: list[str] = []

    class _HangingSession:
        def execute(self, statement: object, *_a: object, **_k: object) -> object:
            text_ = str(statement)
            statements.append(text_)
            if "SELECT 1" in text_:
                raise RuntimeError("canceling statement due to statement timeout")
            return None

    app.dependency_overrides[get_db] = lambda: _HangingSession()
    try:
        response = client.get("/readyz")
    finally:
        app.dependency_overrides.pop(get_db, None)

    assert response.status_code == 503
    assert any("SELECT 1" in s for s in statements), "the probe must actually read"
    assert any("statement_timeout" in s for s in statements), "and must bound itself"


def test_readyz_never_echoes_the_database_error(client: TestClient) -> None:
    """This route is UNAUTHENTICATED, and a DSN in a driver error carries a
    password (#536). The reason belongs in the logs, not the response body.
    """
    from backend.app.db.session import get_db

    secret_ish = "could not connect to postgresql://dataq:hunter2@db:5432/dataq"

    class _LeakySession:
        def execute(self, statement: object, *_a: object, **_k: object) -> object:
            if "SELECT 1" in str(statement):
                raise RuntimeError(secret_ish)
            return None

    app.dependency_overrides[get_db] = lambda: _LeakySession()
    try:
        response = client.get("/readyz")
    finally:
        app.dependency_overrides.pop(get_db, None)

    assert "hunter2" not in response.text
    assert "postgresql://" not in response.text


class _OkSession:
    def execute(self, *_a: object, **_k: object) -> None:
        return None


def _readyz_with_broker(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, probe: Callable[[], None]
) -> Response:
    from backend.app.db.session import get_db
    from backend.app.services.broker_reachability import BrokerReachability

    br = BrokerReachability(probe)
    br.refresh()
    monkeypatch.setattr(main_module, "_broker_reachability", br)
    app.dependency_overrides[get_db] = lambda: _OkSession()
    try:
        return client.get("/readyz")
    finally:
        app.dependency_overrides.pop(get_db, None)


def test_readyz_stays_ready_when_only_the_broker_is_down(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reported, never gating (#2644): a shared broker's blip must not pull every replica."""

    def _down() -> None:
        raise redis.ConnectionError("Error 111 connecting to redis-prod:6379 (redis://:hunter2@x)")

    response = _readyz_with_broker(client, monkeypatch, _down)

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "broker": "unreachable"}
    for leak in ("hunter2", "redis-prod", "6379", "redis://"):
        assert leak not in response.text


def test_readyz_reports_a_reachable_broker(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    response = _readyz_with_broker(client, monkeypatch, lambda: None)

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "broker": "reachable"}


def test_the_api_probes_the_broker_without_anyone_polling_readyz(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Some stacks never call /readyz, so the probe (and its log events) runs from the lifespan."""
    import time

    from backend.app.services.broker_reachability import BrokerReachability

    br = BrokerReachability(lambda: None)
    monkeypatch.setattr(main_module, "_broker_reachability", br)
    with TestClient(app):
        deadline = time.monotonic() + 5
        while br.state() == "unknown" and time.monotonic() < deadline:
            time.sleep(0.02)
        assert br.state() == "reachable"


def test_platform_metrics_start_with_the_api_and_stop_with_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Enabled, the lifespan builds the API's provider with gauges and refreshes the snapshot."""
    import time

    from opentelemetry.sdk.metrics.export import InMemoryMetricReader

    from backend.app.core import platform_metrics
    from backend.app.services import platform_snapshot

    reader = InMemoryMetricReader()
    real_configure = platform_metrics.configure
    calls: list[dict[str, object]] = []

    def _configure(service_name: str, settings: object = None, **kwargs: object) -> bool:
        calls.append({"service": service_name, **kwargs})
        kwargs["metric_readers"] = [reader]
        return real_configure(service_name, **kwargs)  # type: ignore[arg-type]

    refreshed: list[object] = []
    monkeypatch.setattr(platform_metrics, "configure", _configure)
    monkeypatch.setattr(platform_snapshot, "refresh_snapshot", refreshed.append)
    platform_metrics.reset()
    try:
        with TestClient(app):
            deadline = time.monotonic() + 5
            while not refreshed and time.monotonic() < deadline:
                time.sleep(0.02)
            assert refreshed, "the snapshot loop ran"
            assert calls and calls[0]["service"] == "dataq-api" and calls[0]["gauges"] is True
            assert platform_metrics.configured()
        assert not platform_metrics.configured(), "shut down with the app"
    finally:
        platform_metrics.reset()


def test_platform_metrics_off_starts_no_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    from backend.app.core import platform_metrics
    from backend.app.services import platform_snapshot

    refreshed: list[object] = []
    monkeypatch.setattr(platform_snapshot, "refresh_snapshot", refreshed.append)
    platform_metrics.reset()
    with TestClient(app):
        pass
    assert refreshed == [] and not platform_metrics.configured()


# ───────────── poll-staleness watchdog: no duplicate traceback (#1226/#1261) ────────
#
# When every alert channel fails, `CompositePublisher._fan_out_delivered_first`
# already logs a full traceback per failing channel before re-raising the last
# one. `_poll_staleness_loop`'s own `except Exception: logger.exception(...)` used
# to log that SAME last-channel traceback a second time. #1226 fixed it with a
# per-caller `was_already_logged` check; #1261 moved the check into the structlog
# processor chain (`_downgrade_already_logged_exceptions`, core/logging.py) so
# `_poll_staleness_loop` is back to an unconditional `logger.exception(...)` and
# the downgrade happens for ANY caller, not just this one.
#
# `structlog.testing.capture_logs()` clears the app's configured processor list
# for its duration (that's the point — isolate the test from unrelated chain
# config), so it must be told about this specific processor via its `processors=`
# param to exercise it at all. It also derives its OWN `log_level` key straight
# from the bound-logger method name that was called (`exception` → `error`),
# which no downstream processor can influence — so the processor's rewrite is
# only observable on the `level` key it actually writes, not `log_level`. See
# `test_downgrades_a_marked_exception_from_any_caller` in
# `backend/tests/core/test_logging.py` for the real end-to-end proof (the full
# `configure_logging()` pipeline, no `capture_logs()` involved).


async def _run_one_tick(monkeypatch: pytest.MonkeyPatch, tick_error: Exception) -> list[EventDict]:
    """Drive exactly one iteration of `_poll_staleness_loop` whose tick raises
    ``tick_error``, and return the structlog events captured during it.
    """
    stop = asyncio.Event()

    def _boom() -> str:
        stop.set()
        raise tick_error

    monkeypatch.setattr(main_module, "_poll_staleness_tick", _boom)

    with capture_logs(processors=[_downgrade_already_logged_exceptions]) as logs:
        await main_module._poll_staleness_loop(stop, interval_s=60)
    return list(logs)


async def test_poll_staleness_loop_downgrades_an_error_the_composite_already_logged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exc = RuntimeError("every alert channel failed")
    mark_already_logged(exc)

    events = await _run_one_tick(monkeypatch, exc)

    ticks = [e for e in events if e["event"] == "poll_staleness_tick_failed"]
    assert len(ticks) == 1
    assert ticks[0]["level"] == "warning"
    assert "exc_info" not in ticks[0]
    # No exc_info and no per-tick correlation id in this background loop.
    assert ticks[0]["error_type"] == "RuntimeError"


async def test_poll_staleness_loop_still_logs_a_full_traceback_for_anything_else(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The downgrade must be narrow: an ordinary, unmarked exception (a DB error,
    a bug elsewhere in the tick) is NOT the composite's already-logged error, so it
    must still surface with a full traceback — the fix must not go blind to new
    failures in this watchdog, which exists precisely to catch a dead worker.
    """
    events = await _run_one_tick(monkeypatch, RuntimeError("db connection reset"))

    ticks = [e for e in events if e["event"] == "poll_staleness_tick_failed"]
    assert len(ticks) == 1
    assert ticks[0]["log_level"] == "error"
    assert ticks[0].get("exc_info")
