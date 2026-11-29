"""List stored schedules whose cron croniter 7 would read differently or refuse (#2804).

    python -m backend.scripts.audit_cron_croniter7

Read-only. Run it before upgrading croniter to 7.x. Each schedule listed needs its expression
rewritten (or confirmed) first:

- a field that starts at its maximum followed by a step (``59/15``, ``23/6``, ``31/5``,
  ``12/3`` or ``DEC/3``, ``6/1``) means the whole field on croniter 6 and one value on 7, so the
  schedule would quietly fire less often;
- non-ASCII digits or whitespace, an ``H(a-b)``/``R(a-b)`` range outside the field, or a
  ``#`` outside 1 to 5 raise on 7, so the schedule would stop firing.
"""

from __future__ import annotations

import re

from sqlalchemy import select

from backend.app.db.models import Schedule
from backend.app.db.session import get_session

#: (name, minimum, maximum, names that equal the maximum) for the five fields, in order.
_FIELDS: tuple[tuple[str, int, int, frozenset[str]], ...] = (
    ("minute", 0, 59, frozenset()),
    ("hour", 0, 23, frozenset()),
    ("day of month", 1, 31, frozenset()),
    ("month", 1, 12, frozenset({"dec"})),
    ("day of week", 0, 7, frozenset({"sat", "sun"})),
)
_RANGE_FN = re.compile(r"^[HR]\((\d+)-(\d+)\)", re.IGNORECASE)
_NTH = re.compile(r"#(\d+)$")


def croniter7_risks(expression: str) -> list[str]:
    """Why croniter 7 would treat ``expression`` differently; empty when it would not."""
    if not expression.isascii():
        return ["contains non-ASCII characters (croniter 7 refuses them)"]
    fields = expression.split()
    if len(fields) != len(_FIELDS):
        return []
    risks: list[str] = []
    for value, (name, low, high, max_names) in zip(fields, _FIELDS, strict=True):
        dow_max = {"6", "7"} if name == "day of week" else {str(high)}
        for part in value.split(","):
            start, slash, _step = part.partition("/")
            if slash and (start in dow_max or start.lower() in max_names):
                risks.append(f"{name} {part!r} starts at its maximum: one value on croniter 7")
            if match := _RANGE_FN.match(part):
                a, b = int(match.group(1)), int(match.group(2))
                if not (low <= a <= high and low <= b <= high):
                    risks.append(f"{name} {part!r} has a range outside {low}-{high}")
            if (nth := _NTH.search(part)) and not 1 <= int(nth.group(1)) <= 5:
                risks.append(f"{name} {part!r} has an out-of-range '#'")
    return risks


def main(argv: list[str] | None = None) -> int:
    del argv
    session = get_session()
    try:
        rows = session.execute(
            select(Schedule.id, Schedule.suite_id, Schedule.cron, Schedule.enabled)
        ).all()
    finally:
        session.close()
    flagged = [(row, risks) for row in rows if (risks := croniter7_risks(row.cron))]
    print(f"{len(flagged)} of {len(rows)} stored schedule(s) need attention before croniter 7.")
    for row, risks in flagged:
        state = "enabled" if row.enabled else "disabled"
        print(f"  schedule {row.id} (suite {row.suite_id}, {state}): {row.cron!r}")
        for risk in risks:
            print(f"    - {risk}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
