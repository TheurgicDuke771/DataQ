"""Wiring test for the `purge_sessions` beat entry point (#2825)."""

from typing import Any

import pytest

from backend.app.services import session_service
from backend.app.worker import tasks


class _Session:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


class _Settings:
    auth_sessions_retention_days = 11


def test_the_task_passes_the_configured_window_and_closes_its_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session()
    seen: dict[str, Any] = {}

    def _capture(s: Any, *, older_than_days: int) -> int:
        seen.update(session=s, days=older_than_days)
        return 4

    monkeypatch.setattr(tasks, "get_session", lambda: session)
    monkeypatch.setattr(tasks, "get_settings", lambda: _Settings())
    monkeypatch.setattr(session_service, "purge_ended_sessions", _capture)

    assert tasks.purge_sessions() == 4
    assert seen == {"session": session, "days": 11}
    assert session.closed


def test_the_task_closes_its_session_when_the_purge_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session()

    def _boom(_s: Any, *, older_than_days: int) -> int:
        raise RuntimeError("db is on fire")

    monkeypatch.setattr(tasks, "get_session", lambda: session)
    monkeypatch.setattr(tasks, "get_settings", lambda: _Settings())
    monkeypatch.setattr(session_service, "purge_ended_sessions", _boom)

    with pytest.raises(RuntimeError):
        tasks.purge_sessions()
    assert session.closed
