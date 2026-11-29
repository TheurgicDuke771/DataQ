"""`scripts/audit_cron_croniter7` — which stored schedules croniter 7 changes (#2804)."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from backend.scripts import audit_cron_croniter7 as script


@pytest.mark.parametrize(
    "expression",
    [
        "59/15 * * * *",
        "0 23/6 * * *",
        "0 0 31/5 * *",
        "0 0 1 12/3 *",
        "0 0 1 DEC/3 *",
        "0 0 * * 6/1",
        "45/15 * * * *",
    ],
)
def test_a_field_starting_at_its_maximum_with_a_step_is_flagged(expression: str) -> None:
    if expression.startswith("45/15"):
        assert script.croniter7_risks(expression) == []  # 45 is not the maximum
        return
    (risk,) = script.croniter7_risks(expression)
    assert "starts at its maximum" in risk


@pytest.mark.parametrize(
    ("expression", "fragment"),
    [
        ("0 \uff19 * * *", "non-ASCII"),  # a full-width digit nine
        ("H(0-70) * * * *", "range outside 0-59"),
        ("0 0 * * 1#6", "out-of-range '#'"),
    ],
)
def test_what_croniter_7_refuses_is_flagged(expression: str, fragment: str) -> None:
    risks = script.croniter7_risks(expression)
    assert risks and fragment in risks[0]


@pytest.mark.parametrize(
    "expression", ["*/15 * * * *", "0 9 * * 1-5", "30 2 1,15 * *", "0 0 * * 1#2", "0 */6 * * *"]
)
def test_ordinary_expressions_are_not_flagged(expression: str) -> None:
    assert script.croniter7_risks(expression) == []


class _Session:
    closed = False

    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def execute(self, _stmt: Any) -> Any:
        return SimpleNamespace(all=lambda: self._rows)

    def close(self) -> None:
        self.closed = True


def test_the_script_lists_only_the_schedules_at_risk(
    monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    risky = SimpleNamespace(
        id=uuid.uuid4(), suite_id=uuid.uuid4(), cron="59/15 * * * *", enabled=True
    )
    fine = SimpleNamespace(
        id=uuid.uuid4(), suite_id=uuid.uuid4(), cron="*/15 * * * *", enabled=True
    )
    session = _Session([risky, fine])
    monkeypatch.setattr(script, "get_session", lambda: session)

    assert script.main([]) == 0

    out = capsys.readouterr().out
    assert "1 of 2 stored schedule(s)" in out
    assert str(risky.id) in out and str(fine.id) not in out
    assert session.closed
