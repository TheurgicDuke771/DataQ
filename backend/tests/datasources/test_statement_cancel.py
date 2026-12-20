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


class _TdsSession:
    def __init__(
        self, states: list[int], *, in_cancel: bool = False, unsent: list[bool] | None = None
    ) -> None:
        self._states = states
        self._unsent = unsent or [False]
        self.in_cancel = in_cancel
        self.sent = 0

    @property
    def _writer(self) -> Any:
        unsent = self._unsent.pop(0) if len(self._unsent) > 1 else self._unsent[0]
        return SimpleNamespace(_pos=64 if unsent else 8)

    @property
    def state(self) -> int:
        return self._states.pop(0) if len(self._states) > 1 else self._states[0]

    def put_cancel(self) -> None:
        self.sent += 1

    def process_cancel(self) -> None:  # pragma: no cover - reading here is the bug
        raise AssertionError("the watcher must not read the run thread's socket")


def _tds_cursor(session: _TdsSession) -> Any:
    return SimpleNamespace(_session=session, cancel=session.process_cancel)


def test_sql_server_sends_the_attention_once_the_run_is_reading_and_never_reads() -> None:
    from pytds import tds_base

    session = _TdsSession([tds_base.TDS_PENDING, tds_base.TDS_PENDING, tds_base.TDS_READING])
    assert cancel_statement(_driver_connection("pytds.tds_socket"), _tds_cursor(session)) is True
    assert session.sent == 1
    # Blocked before its first token, python-tds is still PENDING: sent once its buffer is empty.
    flushing = _TdsSession([tds_base.TDS_PENDING], unsent=[True, True, True, False])
    assert cancel_statement(_driver_connection("pytds.tds_socket"), _tds_cursor(flushing)) is True
    assert flushing.sent == 1
    assert flushing._unsent == [False]


def test_sql_server_sends_no_second_attention_and_none_to_an_idle_session() -> None:
    from pytds import tds_base

    pending = _TdsSession([tds_base.TDS_READING], in_cancel=True)
    assert cancel_statement(_driver_connection("pytds.tds_socket"), _tds_cursor(pending)) is True
    assert pending.sent == 0
    idle = _TdsSession([tds_base.TDS_IDLE])
    assert cancel_statement(_driver_connection("pytds.tds_socket"), _tds_cursor(idle)) is False
    assert idle.sent == 0
    closed = SimpleNamespace(_session=None)
    assert cancel_statement(_driver_connection("pytds.tds_socket"), closed) is False


def test_a_raw_cursor_is_tracked_while_it_runs_and_refused_once_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stopped: list[Any] = []

    def fake_cancel(_conn: Any, cursor: Any) -> bool:
        stopped.append(cursor)
        return True

    monkeypatch.setattr(statement_cancel, "cancel_statement", fake_cancel)
    with statement_cancel.tracked_cursor("raw", "outside"):
        pass  # no run on this thread: nothing to track
    with watch_for_cancel(lambda: False, poll_s=60) as scope:
        assert statement_cancel.run_cancelled() is False
        with statement_cancel.tracked_cursor("raw", "arrow-read"):
            assert scope.cancel() == 1
        assert statement_cancel.run_cancelled() is True
        with pytest.raises(RunCancelledError), statement_cancel.tracked_cursor("raw", "next"):
            pass
    assert stopped == ["arrow-read"]
    assert statement_cancel.run_cancelled() is False


def test_a_failing_statement_raises_its_own_error_and_is_no_longer_tracked() -> None:
    from sqlalchemy.exc import OperationalError

    engine = create_engine("sqlite://")
    with watch_for_cancel(lambda: False, poll_s=60) as scope:
        with engine.connect() as conn, pytest.raises(OperationalError, match="no such table"):
            conn.execute(text("SELECT * FROM missing"))
        assert scope.cancel() == 0
