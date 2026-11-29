"""Wiring test for the `purge_llm_invocations` beat entry point (#2824)."""

from typing import Any

import pytest

from backend.app.services import llm_retention
from backend.app.worker import tasks


class _Session:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


class _Settings:
    llm_content_retention_days = 30
    audit_retention_days = 400


def test_the_task_clears_then_deletes_on_their_own_windows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session()
    calls: list[tuple[str, Any, int]] = []

    def _clear(s: Any, *, older_than_days: int) -> int:
        calls.append(("clear", s, older_than_days))
        return 3

    def _delete(s: Any, *, older_than_days: int) -> int:
        calls.append(("delete", s, older_than_days))
        return 2

    monkeypatch.setattr(tasks, "get_session", lambda: session)
    monkeypatch.setattr(tasks, "get_settings", _Settings)
    monkeypatch.setattr(llm_retention, "clear_expired_content", _clear)
    monkeypatch.setattr(llm_retention, "delete_expired_invocations", _delete)

    assert tasks.purge_llm_invocations() == {"cleared": 3, "deleted": 2}
    assert calls == [("clear", session, 30), ("delete", session, 400)]
    assert session.closed


def test_the_task_closes_its_session_when_the_sweep_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session()

    def _boom(_s: Any, *, older_than_days: int) -> int:
        raise RuntimeError("db is on fire")

    monkeypatch.setattr(tasks, "get_session", lambda: session)
    monkeypatch.setattr(tasks, "get_settings", _Settings)
    monkeypatch.setattr(llm_retention, "clear_expired_content", _boom)

    with pytest.raises(RuntimeError):
        tasks.purge_llm_invocations()
    assert session.closed
