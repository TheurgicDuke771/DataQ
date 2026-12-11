"""Audit-chain verification: the walk `GET /admin/audit-events/verify` and the daily task run.

Seeds a real hash chain into the scratch database (`PERF_DATABASE_URL`), each row hashed by
`compute_row_hash` exactly as `_chain_pending_audit_events` writes it, then measures
`audit_chain.verify_chain` over it. Peak Python memory is the number the walk is designed to
hold flat as the history grows.
"""

from __future__ import annotations

import time
import tracemalloc
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from sqlalchemy import text

from backend.scripts.perf.cases_db import _counted, _session
from backend.scripts.perf.harness import Case, Metric, register

ROW_TIERS = {"10k": 10_000, "100k": 100_000, "1m": 1_000_000}
CI_TIER = "10k"
#: One event in this many is a config change; the rest are reads (phase 2 outnumbers phase 1).
CONFIG_EVERY = 5
#: Rows per INSERT while seeding: seeding must not set the child's peak.
SEED_CHUNK = 5_000
#: Roughly 1 KB of JSON per row, the size the earlier measurement used.
_PAYLOAD = {f"field_{i:02d}": "x" * 40 for i in range(20)}

_INSERT = text("""
    INSERT INTO audit_events (id, occurred_at, action_class, action, entity_type, entity_id,
                              actor_kind, after, request_id, prev_hash, row_hash)
    SELECT * FROM unnest(
        CAST(:ids AS uuid[]), CAST(:occurred AS timestamptz[]), CAST(:classes AS text[]),
        CAST(:actions AS text[]), CAST(:entity_types AS text[]), CAST(:entity_ids AS uuid[]),
        CAST(:actor_kinds AS text[]), CAST(:afters AS jsonb[]), CAST(:request_ids AS text[]),
        CAST(:prevs AS text[]), CAST(:hashes AS text[])
    )
""")


def _seeded(session: Any, rows: int) -> bool:
    have = session.scalar(text("SELECT count(*) FROM audit_events")) or 0
    head = session.scalar(text("SELECT head_hash FROM audit_chain_state WHERE id = 1"))
    return bool(have == rows and head)


def seed(rows: int) -> None:
    """A clean chain of `rows` events, oldest first, one second apart."""
    import json

    from backend.app.services.audit_chain import compute_row_hash

    with _session() as session:
        if _seeded(session, rows):
            return
        session.execute(text("TRUNCATE audit_events, audit_chain_checkpoints"))
        start = datetime.now(UTC) - timedelta(seconds=rows + 60)
        prev: str | None = None
        last_id: uuid.UUID | None = None
        for offset in range(0, rows, SEED_CHUNK):
            batch: dict[str, list[Any]] = {
                k: []
                for k in (
                    "ids",
                    "occurred",
                    "classes",
                    "actions",
                    "entity_types",
                    "entity_ids",
                    "actor_kinds",
                    "afters",
                    "request_ids",
                    "prevs",
                    "hashes",
                )
            }
            for i in range(offset, min(offset + SEED_CHUNK, rows)):
                config = i % CONFIG_EVERY == 0
                event = SimpleNamespace(
                    id=uuid.uuid4(),
                    occurred_at=start + timedelta(seconds=i),
                    action_class="config" if config else "access",
                    action="check.update" if config else "run.read",
                    entity_type="check" if config else "run",
                    entity_id=uuid.uuid4(),
                    actor_kind="pat",
                    before=None,
                    after={**_PAYLOAD, "seq": i},
                    request_id=f"perf-{i}",
                )
                row_hash = compute_row_hash(event, prev)
                batch["ids"].append(event.id)
                batch["occurred"].append(event.occurred_at)
                batch["classes"].append(event.action_class)
                batch["actions"].append(event.action)
                batch["entity_types"].append(event.entity_type)
                batch["entity_ids"].append(event.entity_id)
                batch["actor_kinds"].append(event.actor_kind)
                batch["afters"].append(json.dumps(event.after))
                batch["request_ids"].append(event.request_id)
                batch["prevs"].append(prev)
                batch["hashes"].append(row_hash)
                prev, last_id = row_hash, event.id
            session.execute(_INSERT, batch)
        session.execute(
            text(
                "INSERT INTO audit_chain_state (id, head_hash, head_event_id, updated_at) "
                "VALUES (1, :h, :e, now()) ON CONFLICT (id) DO UPDATE "
                "SET head_hash = :h, head_event_id = :e, updated_at = now()"
            ),
            {"h": prev, "e": last_id},
        )
        session.commit()
        session.execute(text("ANALYZE audit_events"))
        session.commit()


def _verify(rows: int) -> list[Metric]:
    from backend.app.services import audit_chain

    with _session() as session:
        tracemalloc.start()
        try:
            with _counted(session) as statements:
                started = time.perf_counter()
                result = audit_chain.verify_chain(session)
                elapsed = time.perf_counter() - started
            _current, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
    return [
        Metric("verified_count", float(result.verified_count), "rows", "exact"),
        Metric("chain_ok", 1.0 if result.ok else 0.0, "bool", "exact"),
        Metric("verify_statements", float(len(statements)), "queries", "strict"),
        Metric("verify_peak_py_mib", peak / (1024 * 1024), "MiB", "band"),
        Metric("verify_wall_s", elapsed, "s", "observe"),
        Metric("rows_per_s", rows / elapsed if elapsed else 0.0, "rows/s", "observe"),
    ]


def _bind(rows: int) -> Callable[[], list[Metric]]:
    def run() -> list[Metric]:
        return _verify(rows)

    return run


def _prepare(rows: int) -> Callable[[], None]:
    def prepare() -> None:
        seed(rows)

    return prepare


def _register() -> None:
    for tier, rows in ROW_TIERS.items():
        register(
            Case(
                id=f"audit_verify.{tier}",
                family="audit_verify",
                datasource="postgres",
                tier=f"{tier} hashed audit events (~1 KB payloads)",
                fn=_bind(rows),
                prepare=_prepare(rows),
                tags=("full", "ci") if tier == CI_TIER else ("full",),
            )
        )


_register()
