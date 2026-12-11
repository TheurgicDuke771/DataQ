"""Wiring test for the `reap_stuck_runs` beat entry point (#309)."""

from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

from backend.app.services import run_service, workspace_health_service
from backend.app.worker import tasks


def test_reaper_task_passes_threshold_returns_count_and_closes_session(monkeypatch: Any) -> None:
    captured: dict[str, Any] = {}

    class _Session:
        def __init__(self) -> None:
            self.closed = False

        def close(self) -> None:
            self.closed = True

    class _Settings:
        stuck_run_threshold_minutes = 75
        stuck_queued_run_threshold_minutes = 20
        redis_url = "redis://broker:6379/0"

    session = _Session()
    reaped = [SimpleNamespace(), SimpleNamespace()]

    monkeypatch.setattr(tasks, "get_session", lambda: session)
    monkeypatch.setattr(tasks, "get_settings", lambda: _Settings())

    def _capture(
        _session: Any,
        *,
        threshold_minutes: int,
        queued_threshold_minutes: int,
        broker_idle: Callable[[], bool],
    ) -> list[Any]:
        captured["session"] = _session
        captured["threshold_minutes"] = threshold_minutes
        captured["queued_threshold_minutes"] = queued_threshold_minutes
        captured["broker_idle"] = broker_idle()
        return reaped

    monkeypatch.setattr(run_service, "reap_stuck_runs", _capture)
    probed: list[tuple[str, tuple[str, ...]]] = []

    def _idle(url: str, queues: Any) -> bool:
        probed.append((url, tuple(queues)))
        return True

    monkeypatch.setattr(workspace_health_service, "broker_holds_no_messages", _idle)

    assert tasks.reap_stuck_runs() == 2
    assert captured["session"] is session
    assert captured["threshold_minutes"] == 75
    assert captured["queued_threshold_minutes"] == 20
    assert captured["broker_idle"] is True
    assert probed == [("redis://broker:6379/0", ("celery", "llm"))]
    assert session.closed is True
