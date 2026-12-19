"""A cancelled run's in-flight datasource statement is cancelled, and no new one starts (#3107)."""

from __future__ import annotations

import threading
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import create_engine, text

from backend.app.datasources import statement_cancel
from backend.app.datasources.statement_cancel import (
    RunCancelledError,
    StatementScope,
    cancel_statement,
    watch_for_cancel,
)


def _driver_connection(module: str) -> Any:
    calls: list[str] = []
    cls = type("Conn", (), {"cancel": lambda self: calls.append("cancel")})
    cls.__module__ = module
    conn = cls()
    conn.calls = calls
    return conn


def _sa_connection(dbapi_connection: Any) -> Any:
    return SimpleNamespace(
        engine=object(), connection=SimpleNamespace(dbapi_connection=dbapi_connection)
    )


def test_a_cancelled_scope_refuses_the_next_statement_but_not_dataqs_own_database() -> None:
    datasource, own = create_engine("sqlite://"), create_engine("sqlite://")
    cancelled = threading.Event()
    with watch_for_cancel(cancelled.is_set, exclude=own, poll_s=0.01) as scope:
        with datasource.connect() as conn:
            assert conn.execute(text("SELECT 1")).scalar() == 1
        scope.cancel()
        with datasource.connect() as conn, pytest.raises(RunCancelledError):
            conn.execute(text("SELECT 1"))
        with own.connect() as conn:
            assert conn.execute(text("SELECT 2")).scalar() == 2
    # Outside the scope nothing is tracked or refused.
    with datasource.connect() as conn:
        assert conn.execute(text("SELECT 3")).scalar() == 3


def test_another_threads_statements_are_not_the_runs() -> None:
    engine = create_engine("sqlite://")
    seen: list[Any] = []
    with watch_for_cancel(lambda: False, poll_s=60) as scope:
        scope.cancel()

        def other() -> None:
            with engine.connect() as conn:
                seen.append(conn.execute(text("SELECT 1")).scalar())

        thread = threading.Thread(target=other)
        thread.start()
        thread.join()
    assert seen == [1]


def test_the_watcher_cancels_the_statements_in_flight_once_the_probe_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cancelled = threading.Event()
    stopped: list[Any] = []

    def fake_cancel(_conn: Any, cursor: Any) -> bool:
        stopped.append(cursor)
        return True

    monkeypatch.setattr(statement_cancel, "cancel_statement", fake_cancel)
    with watch_for_cancel(cancelled.is_set, poll_s=0.01) as scope:
        conn = _sa_connection("dbapi")
        scope.started(conn, "cursor-1")
        cancelled.set()
        for _ in range(500):
            if scope.cancelled:
                break
            threading.Event().wait(0.01)
    assert scope.cancelled
    assert stopped == ["cursor-1"]


def test_a_failing_probe_is_logged_and_polled_again(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    def probe() -> bool:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("db away")
        return True

    with watch_for_cancel(probe, poll_s=0.01) as scope:
        for _ in range(500):
            if scope.cancelled:
                break
            threading.Event().wait(0.01)
    assert scope.cancelled


def test_a_finished_statement_is_not_cancelled() -> None:
    scope = StatementScope(exclude=None)
    conn = _sa_connection(_driver_connection("psycopg2.ext"))
    scope.started(conn, "cursor")
    scope.finished("cursor")
    assert scope.cancel() == 0
    assert conn.connection.dbapi_connection.calls == []


@pytest.mark.parametrize("module", ["psycopg2.extensions", "psycopg.connection"])
def test_postgres_drivers_cancel_on_the_connection(module: str) -> None:
    conn = _driver_connection(module)
    assert cancel_statement(conn, object()) is True
    assert conn.calls == ["cancel"]


def test_pymysql_kills_the_query_from_a_second_session(monkeypatch: pytest.MonkeyPatch) -> None:
    killed: list[Any] = []
    monkeypatch.setattr(statement_cancel, "_kill_mysql_query", killed.append)
    conn = _driver_connection("pymysql.connections")
    assert cancel_statement(conn, object()) is True
    assert killed == [conn]
    assert conn.calls == []


def test_other_drivers_cancel_through_the_cursor_or_say_they_cannot() -> None:
    cursor_calls: list[str] = []
    cursor = type("Cur", (), {"cancel": lambda self: cursor_calls.append("cancel")})()
    assert cancel_statement(_driver_connection("trino.dbapi"), cursor) is True
    assert cursor_calls == ["cancel"]
    assert cancel_statement(_driver_connection("snowflake.connector"), object()) is False


def test_a_cancel_that_raises_is_logged_and_the_rest_still_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def flaky(conn: Any, cursor: Any) -> bool:
        if cursor == "bad":
            raise OSError("socket closed")
        return True

    monkeypatch.setattr(statement_cancel, "cancel_statement", flaky)
    scope = StatementScope(exclude=None)
    for cursor in ("bad", "good"):
        conn = _sa_connection(cursor)
        scope.started(conn, cursor)
    assert scope.cancel() == 1
