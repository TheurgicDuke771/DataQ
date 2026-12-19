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
        if conn.engine is self._exclude:
            return
        with self._lock:
            if self.cancelled:
                raise RunCancelledError
            self._active[id(cursor)] = (conn.connection.dbapi_connection, cursor)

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


def _before(conn: Any, cursor: Any, *_: Any) -> None:
    scope = _scope()
    if scope is not None:
        scope.started(conn, cursor)


def _after(_conn: Any, cursor: Any, *_: Any) -> None:
    scope = _scope()
    if scope is not None:
        scope.finished(cursor)


def _error(context: Any) -> None:
    scope = _scope()
    if scope is not None and context.cursor is not None:
        scope.finished(context.cursor)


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
    cancel = getattr(cursor, "cancel", None)
    if callable(cancel):  # Trino, Athena, Databricks, python-tds
        cancel()
        return True
    return False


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
