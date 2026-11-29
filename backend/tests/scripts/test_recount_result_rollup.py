"""`scripts/recount_result_rollup` — a dry run unless told to apply (#2756)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

from backend.app.services.result_rollup import Drift
from backend.scripts import recount_result_rollup as script


class _Session:
    closed = False

    def close(self) -> None:
        self.closed = True


_DRIFT = Drift(uuid.uuid4(), datetime(2026, 11, 1, 9, tzinfo=UTC), "pass", 6, 1)


@pytest.mark.parametrize(
    ("argv", "called", "hours"),
    [
        ([], "find_drift", None),
        (["--hours", "720"], "find_drift", 720),
        (["--apply"], "reconcile", None),
        (["--apply", "--hours", "48"], "reconcile", 48),
    ],
)
def test_reports_by_default_and_repairs_only_with_apply(
    monkeypatch: pytest.MonkeyPatch, capsys: Any, argv: list[str], called: str, hours: int | None
) -> None:
    session = _Session()
    seen: dict[str, Any] = {}

    def _fake(name: str) -> Any:
        def run(s: Any, *, hours: int | None) -> list[Drift]:
            seen.update(fn=name, session=s, hours=hours)
            return [_DRIFT]

        return run

    monkeypatch.setattr(script, "get_session", lambda: session)
    monkeypatch.setattr(script, "find_drift", _fake("find_drift"))
    monkeypatch.setattr(script, "reconcile", _fake("reconcile"))

    assert script.main(argv) == 0

    assert seen == {"fn": called, "session": session, "hours": hours}
    assert session.closed
    out = capsys.readouterr().out
    assert ("repaired" if called == "reconcile" else "would repair") in out
    assert str(_DRIFT.suite_id) in out and "held 6, counted 1" in out


@pytest.mark.parametrize("hours", ["0", "-3"])
def test_a_non_positive_span_is_refused(hours: str) -> None:
    with pytest.raises(SystemExit) as exc:
        script.main(["--hours", hours])
    assert exc.value.code == 2
