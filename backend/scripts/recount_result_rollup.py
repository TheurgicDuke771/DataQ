"""Recount the dashboard's hourly result table from the results themselves.

    python -m backend.scripts.recount_result_rollup              # dry run, every hour
    python -m backend.scripts.recount_result_rollup --hours 720  # dry run, last 30 days
    python -m backend.scripts.recount_result_rollup --apply      # repair every hour

The daily reconcile repairs the last 48 hours. Run this after a database restore or a manual
edit, when older hours may have drifted. The dry run changes nothing; `--apply` repairs each
drifted bucket under the same locks the writers take, so it is safe beside a running worker.
"""

from __future__ import annotations

import argparse

from backend.app.db.session import get_session
from backend.app.services.result_rollup import Drift, find_drift, reconcile


def _report(drift: list[Drift], *, applied: bool, hours: int | None) -> None:
    span = "every hour" if hours is None else f"the last {hours} hour(s)"
    verb = "repaired" if applied else "would repair"
    print(f"{verb} {len(drift)} bucket(s) over {span}.")
    for d in drift:
        where = f"suite {d.suite_id}  {d.hour.isoformat()}  {d.status}"
        print(f"  {where}: held {d.held}, counted {d.counted}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--hours",
        type=int,
        default=None,
        help="recount only the last N hours (default: every hour)",
    )
    parser.add_argument(
        "--apply", action="store_true", help="repair the drift (default: report only)"
    )
    args = parser.parse_args(argv)
    if args.hours is not None and args.hours <= 0:
        parser.error("--hours must be a positive number of hours")
    session = get_session()
    try:
        drift = (reconcile if args.apply else find_drift)(session, hours=args.hours)
    finally:
        session.close()
    _report(drift, applied=args.apply, hours=args.hours)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
