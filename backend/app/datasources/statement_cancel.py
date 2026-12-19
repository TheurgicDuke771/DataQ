"""Stopping a cancelled run's in-flight datasource statement (#3107).

A Celery revoke cannot stop a task that has started, and killing the worker child would leave
the statement running on the customer's database. So while a run executes, every statement its
thread sends through SQLAlchemy (DataQ's own and GX's engines alike) is tracked, and a watcher
thread polls the run's status. Once the run is cancelled the in-flight statement is cancelled
through its driver and no new one starts.

DataQ's own database engine is excluded: the run still persists its outcome through it.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from sqlalchemy import event
from sqlalchemy.engine import Engine

from backend.app.core.errors import SafeMonitorError
from backend.app.core.logging import get_logger

log = get_logger(__name__)

#: How often the watcher reads the run's status.
CANCEL_POLL_S = 2.0
_JOIN_S = 5.0
_TDS_SETTLE_S = 2.0
_TDS_HEADER = 8


class RunCancelledError(SafeMonitorError, RuntimeError):
    """Raised in place of a statement a cancelled run would have sent."""

    def __init__(self) -> None:
        super().__init__("The run was cancelled, so DataQ stopped sending its queries.")


class StatementScope:
    """The statements one run's thread has in flight, and whether the run was cancelled."""

    def __init__(self, exclude: Any) -> None:
        self._exclude = exclude
        self._lock = threading.Lock()
        self._active: dict[int, tuple[Any, Any]] = {}
        self.cancelled = False

    def started(self, conn: Any, cursor: Any) -> None:
        if conn.engine is not self._exclude:
            self.track(conn.connection.dbapi_connection, cursor)

    def track(self, dbapi_connection: Any, cursor: Any) -> None:
        with self._lock:
            if self.cancelled:
                raise RunCancelledError
            self._active[id(cursor)] = (dbapi_connection, cursor)

    def finished(self, cursor: Any) -> None:
        with self._lock:
            self._active.pop(id(cursor), None)

    def cancel(self) -> int:
        """Refuse new statements and cancel the ones in flight; return how many were cancelled."""
        with self._lock:
            self.cancelled = True
            in_flight = list(self._active.values())
        stopped = 0
        for dbapi_connection, cursor in in_flight:
            try:
                if cancel_statement(dbapi_connection, cursor):
                    stopped += 1
                else:
                    log.warning(
                        "statement_cancel_unsupported",
                        driver=type(dbapi_connection).__module__.split(".")[0],
                    )
            except Exception as exc:
                log.warning("statement_cancel_failed", error_type=type(exc).__name__)
        return stopped


_SCOPES: dict[int, StatementScope] = {}
_LISTENING = False
_LISTEN_LOCK = threading.Lock()


def _scope() -> StatementScope | None:
    return _SCOPES.get(threading.get_ident())


def run_cancelled() -> bool:
    """Was the run executing on this thread cancelled? For work SQLAlchemy never sees."""
    scope = _scope()
    return scope is not None and scope.cancelled


@contextmanager
def tracked_cursor(dbapi_connection: Any, cursor: Any) -> Iterator[None]:
    """Track a statement sent on a raw DB-API cursor, which SQLAlchemy's events never see."""
    scope = _scope()
    if scope is None:
        yield
        return
    scope.track(dbapi_connection, cursor)
    try:
        yield
    finally:
        scope.finished(cursor)


def _before(conn: Any, cursor: Any, *_: Any) -> None:
    scope = _scope()
    if scope is not None:
        scope.started(conn, cursor)


def _after(_conn: Any, cursor: Any, *_: Any) -> None:
    scope = _scope()
    if scope is not None:
        scope.finished(cursor)


def _error(context: Any) -> None:
    # `ExceptionContext.cursor` is declared but never set (SQLAlchemy 2.0): read it off the
    # execution context, which a failed connect or pre-ping does not have.
    cursor = getattr(context.execution_context, "cursor", None)
    scope = _scope()
    if scope is not None and cursor is not None:
        scope.finished(cursor)


def _listen() -> None:
    global _LISTENING
    with _LISTEN_LOCK:
        if _LISTENING:
            return
        event.listen(Engine, "before_cursor_execute", _before)
        event.listen(Engine, "after_cursor_execute", _after)
        event.listen(Engine, "handle_error", _error)
        _LISTENING = True


def cancel_statement(dbapi_connection: Any, cursor: Any) -> bool:
    """Ask the database to stop the statement ``cursor`` is running; False if the driver offers
    no way. Called from the watcher thread, so only thread-safe cancels are used."""
    driver = type(dbapi_connection).__module__.split(".")[0]
    if driver in ("psycopg2", "psycopg"):
        dbapi_connection.cancel()
        return True
    if driver == "pymysql":
        _kill_mysql_query(dbapi_connection)
        return True
    if driver == "pytds":
        return _send_tds_attention(cursor)
    cancel = getattr(cursor, "cancel", None)
    if callable(cancel):  # Trino, Athena, Databricks, pyodbc
        cancel()
        return True
    return False


def _send_tds_attention(cursor: Any) -> bool:
    """Send TDS's attention signal and nothing more. `Cursor.cancel()` would also read the reply
    off the socket the run's thread is blocked reading; that thread drains it instead. The
    signal waits until the statement's last packet is on the wire (python-tds resets its write
    buffer after each send), so the two never interleave."""
    from pytds import tds_base

    session = getattr(cursor, "_session", None)
    if session is None:
        return False
    deadline = time.monotonic() + _TDS_SETTLE_S
    while not _tds_sent(session, tds_base):
        if session.state == tds_base.TDS_IDLE or time.monotonic() > deadline:
            return False
        time.sleep(0.05)
    if not session.in_cancel:
        session.put_cancel()
    return True


def _tds_sent(session: Any, tds_base: Any) -> bool:
    if session.state == tds_base.TDS_READING:
        return True
    return bool(session.state == tds_base.TDS_PENDING and session._writer._pos == _TDS_HEADER)


def _kill_mysql_query(dbapi_connection: Any) -> None:
    """MySQL stops a statement only on `KILL QUERY` from another session, opened as the same
    user against the same server, with the same TLS context."""
    import pymysql  # type: ignore[import-untyped]  # PyMySQL ships no stubs

    killer = pymysql.connect(
        host=dbapi_connection.host,
        port=dbapi_connection.port,
        user=dbapi_connection.user,
        password=dbapi_connection.password,
        ssl=dbapi_connection.ctx if dbapi_connection.ssl else None,
        connect_timeout=10,
    )
    try:
        with killer.cursor() as cursor:
            cursor.execute("KILL QUERY %s", (dbapi_connection.thread_id(),))
    finally:
        killer.close()


@contextmanager
def watch_for_cancel(
    is_cancelled: Callable[[], bool],
    *,
    exclude: Any = None,
    poll_s: float = CANCEL_POLL_S,
) -> Iterator[StatementScope]:
    """Track this thread's datasource statements while a watcher polls ``is_cancelled``.

    ``exclude`` is the engine (or a connection of it) that statements are never tracked on:
    DataQ's own database, which the run keeps using to persist its outcome."""
    _listen()
    scope = StatementScope(getattr(exclude, "engine", exclude))
    ident = threading.get_ident()
    _SCOPES[ident] = scope
    stop = threading.Event()

    def _watch() -> None:
        while not stop.wait(poll_s):
            try:
                cancelled = is_cancelled()
            except Exception as exc:
                log.warning("run_cancel_probe_failed", error_type=type(exc).__name__)
                continue
            if cancelled:
                stopped = scope.cancel()
                log.info("run_statements_cancelled", in_flight=stopped)
                return

    watcher = threading.Thread(target=_watch, name="dataq-run-cancel-watch", daemon=True)
    watcher.start()
    try:
        yield scope
    finally:
        stop.set()
        watcher.join(_JOIN_S)
        _SCOPES.pop(ident, None)
