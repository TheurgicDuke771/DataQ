"""Hash-chain tamper-evidence over `audit_events` — ADR 0041 §9 / #1460.

The chain proves a row was not silently rewritten *within* what it covers; the
external anchor (`core/tamper_anchor.py`) is the load-bearing half, because a
chain alone proves nothing to an attacker with write access to the whole table —
they can recompute it forward from wherever they edited. See ADR 0041 §9 for the
stated threat model.
"""

from __future__ import annotations

import hashlib
import heapq
import itertools
import json
import uuid
from collections.abc import Collection, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import and_, event, exists, func, or_, select, text, true
from sqlalchemy.orm import Session, aliased

from backend.app.core.config import get_settings
from backend.app.db.models import (
    AUDIT_ACTION_CLASSES,
    AuditChainCheckpoint,
    AuditChainState,
    AuditEvent,
)

#: The singleton `audit_chain_state` row id. Seeded by the migration; `_ensure_chain_state_row`
#: is defense-in-depth for a session that only ran `Base.metadata.create_all` (tests).
_STATE_ROW_ID = 1

#: Fields hashed alongside `prev_hash` — every column on `AuditEvent` that is
#: genuinely immutable once written.
#:
#: `actor_user_id` and `actor_label` are DELIBERATELY EXCLUDED, and this is a
#: correctness requirement, not a stylistic choice: ADR 0041 §2.6.5 documents
#: both as mutable by design. `actor_user_id` is `ON DELETE SET NULL` — a real
#: user deletion (offboarding, not tampering) nulls it out via a Postgres FK
#: cascade that never goes through `record()`/this module at all. And the same
#: section names pseudonymizing `actor_label` in place as the exact mechanism
#: G2 erasure needs. A first version of this hash included both fields; a real
#: (test-triggered) user deletion then flipped `actor_user_id` to NULL on an
#: already-hashed row, and `verify_chain` reported every event downstream as
#: tampered — a false positive on ordinary, expected system behavior, which is
#: worse for a compliance feature than under-covering: an admin who sees
#: "broken" here has no way to tell a real attack from routine offboarding.
_HASH_FIELDS: tuple[str, ...] = (
    "id",
    "occurred_at",
    "action_class",
    "action",
    "entity_type",
    "entity_id",
    "actor_kind",
    "before",
    "after",
    "request_id",
)


def _coerce(value: Any) -> Any:
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def _canonical(event: object, overrides: Mapping[str, Any] | None) -> dict[str, Any]:
    values = {name: getattr(event, name) for name in _HASH_FIELDS}
    values.update(overrides or {})
    return {name: _coerce(values[name]) for name in _HASH_FIELDS}


def compute_row_hash(
    event: object, prev_hash: str | None, *, overrides: Mapping[str, Any] | None = None
) -> str:
    """Deterministic sha256 over `event`'s content and its chain position.

    Called both when a row is written (with the real `prev_hash`) and when
    `verify_chain` recomputes it from what is stored — the two MUST agree on
    exactly what goes in, which is why this is the only place either does it.
    `overrides` replaces hashed fields, so a scrub can hash the row it is about to write.
    `event` is an `AuditEvent` or a result row selecting the same columns.
    """
    payload = {"prev_hash": prev_hash, **_canonical(event, overrides)}
    encoded = json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _ensure_chain_state_row(session: Session) -> None:
    session.execute(
        text(
            "INSERT INTO audit_chain_state (id, head_hash, head_event_id, updated_at) "
            "VALUES (:id, NULL, NULL, now()) ON CONFLICT (id) DO NOTHING"
        ),
        {"id": _STATE_ROW_ID},
    )


def _lock_chain_state(session: Session) -> AuditChainState:
    """Lock the singleton head row for the rest of this transaction.

    No contention-timeout tolerance here (contrast `connection_lock.py`'s
    best-effort retry): a phase-1 audit write is fail-closed by ADR 0041 §2.1,
    and silently proceeding without a lock would risk two concurrent writers
    computing the same `prev_hash` — a lock we swallow the failure of would
    itself defeat the chain it exists to protect.
    """
    _ensure_chain_state_row(session)
    state = session.get(AuditChainState, _STATE_ROW_ID, with_for_update=True)
    if state is None:  # pragma: no cover — the INSERT above guarantees existence
        raise RuntimeError("audit_chain_state singleton row is missing after ensure-insert")
    return state


#: `session.info` slot where `audit_service.record` parks events until they are hashed.
PENDING_CHAIN_KEY = "audit_events_pending_chain"


@event.listens_for(Session, "before_commit")
def _chain_pending_audit_events(session: Session) -> None:
    """Extend the chain onto any newly-added, not-yet-hashed `AuditEvent` rows,
    right before this session's transaction commits.

    Deliberately NOT done inside `audit_service.record()` itself: `record()`'s
    own contract (ADR 0041 §2.1, tested by
    `test_record_adds_to_the_caller_transaction_and_never_commits`) is that it
    adds to the caller's transaction WITHOUT flushing or committing — a
    premature flush could hit FK/ordering issues against entities the caller
    hasn't finished constructing yet. Hooking `before_commit` gets the same
    fail-closed guarantee (a hashing failure here aborts the whole `commit()`,
    exactly as if the audit write itself had failed) without record() knowing
    anything about hashing.

    Registered globally on `Session` at import time (this module is imported by
    `audit_service`, which every audit-writing call site already imports) —
    fires on every session commit, so the `if not pending` fast path below
    matters: it must cost nothing for the overwhelming majority of commits that
    touch no audit event at all.
    """
    # `session.new` iterates in `add()` order (it is dict-backed) — which IS the
    # correct chain order for events from one commit, since Postgres `now()`
    # returns the TRANSACTION's start time: two events in the same transaction
    # get the IDENTICAL `occurred_at`, so sorting by `(occurred_at, id)` would
    # tie-break on a random UUID instead of preserving call order. Sorting by
    # `occurred_at` ALONE and relying on Python's stable sort keeps that
    # relative order for genuine ties, while still ordering events correctly
    # across separate, sequential commits.
    # `session.new` alone misses an event flushed before commit (an explicit
    # flush, or the autoflush of any later query): a clean object is only weakly
    # held, so the identity map cannot be scanned either. `record()` keeps a
    # strong ref in `session.info` for exactly this (#1920). Objects a rollback
    # expunged are no longer `in session` and are dropped here.
    recorded = session.info.pop(PENDING_CHAIN_KEY, [])
    seen: set[int] = set()
    pending = []
    for obj in list(session.new) + recorded:
        if (
            isinstance(obj, AuditEvent)
            and obj.row_hash is None
            and obj in session
            and id(obj) not in seen
        ):
            seen.add(id(obj))
            pending.append(obj)
    if not pending:
        return
    session.flush(pending)  # materializes server-generated id/occurred_at
    pending.sort(key=lambda e: e.occurred_at)
    state = _lock_chain_state(session)
    for ev in pending:
        ev.prev_hash = state.head_hash
        ev.row_hash = compute_row_hash(ev, state.head_hash)
        state.head_hash = ev.row_hash
        state.head_event_id = ev.id
    session.flush(pending)


@dataclass(frozen=True)
class ChainBreak:
    """The first row whose stored chain position could not be reproduced.

    `occurred_at` is `None` in the one case where the blamed row could not be
    loaded at all — its hash is referenced by a pointer (the chain head, or
    another row's `prev_hash`) but the row itself is gone with no checkpoint
    explaining why. That is itself the finding: a deletion outside the
    documented retention path.
    """

    event_id: uuid.UUID
    occurred_at: datetime | None
    expected_prev_hash: str | None
    actual_prev_hash: str | None


@dataclass(frozen=True)
class VerifiedScrub:
    """A scrub event reached and verified on the walk from the head: the only kind trusted."""

    event_id: uuid.UUID
    #: Chain position, 0 at the head; larger is older. Unlike `occurred_at`, it cannot be set by
    #: whoever writes the row.
    position: int
    target_event_id: uuid.UUID
    target_row_hash: str | None
    residual_hash: str | None


@dataclass(frozen=True)
class ChainVerification:
    """The chain's state as of this call — every field an admin needs to answer
    "has this been tampered with", not just a boolean.
    """

    verified_count: int
    #: Rows with no `row_hash` dated before the chain started — written before it shipped.
    #: Reported, never silently folded into either "verified" or "broken".
    unverifiable_legacy_count: int
    chain_head_hash: str | None
    first_break: ChainBreak | None
    #: Rows whose content no longer recomputes to their own hash because a payload path was
    #: scrubbed, each vouched for by a verified scrub event. Included in `verified_count`.
    scrubbed_count: int = 0
    #: Target id -> (its row_hash, its hash after the scrub), from the newest verified scrub event.
    scrub_claims: dict[uuid.UUID, tuple[str | None, str | None]] = field(default_factory=dict)
    verified_scrubs: tuple[VerifiedScrub, ...] = ()
    #: row_hash -> chain position (0 at the head), for the verified rows `verify_chain` was asked
    #: to track.
    positions: dict[str, int] = field(default_factory=dict)
    #: Hashed rows no link from the head leads to: a fork, or a row inserted beside the chain.
    #: ``None`` after a break, where the walk stopped before it could tell. Rows already past the
    #: last purge's cutoff are left out: that purge, or the next, deletes them.
    unreached_count: int | None = None
    #: Up to `MAX_UNREACHED_REPORTED` of them, newest first. Fewer, or none, when too many events
    #: were committed during the walk to tell the two apart.
    unreached_event_ids: tuple[uuid.UUID, ...] = ()
    #: Rows with no `row_hash` dated more than `_LEGACY_GRACE` after the chain started. DataQ
    #: hashes every event it writes, so none has an honest origin. Rows past the last purge's
    #: cutoff are left out, as for unreached rows.
    late_unhashed_count: int = 0
    #: Up to `MAX_UNREACHED_REPORTED` of them, newest first.
    late_unhashed_event_ids: tuple[uuid.UUID, ...] = ()

    @property
    def ok(self) -> bool:
        return (
            self.first_break is None and not self.unreached_count and not self.late_unhashed_count
        )


MAX_UNREACHED_REPORTED = 20
#: How long after the chain started an unhashed event still counts as history: a rolling deploy
#: can run code from before the chain beside code that hashes.
_LEGACY_GRACE = timedelta(days=1)
#: Events committed during a walk that are told apart from unreached rows, one lookup each.
_MAX_APPENDED_LOOKUPS = 50


def legitimate_purge_cutoff(session: Session) -> datetime | None:
    """The latest checkpoint cutoff a real retention sweep could have written.

    A sweep's cutoff is ``now - AUDIT_RETENTION_DAYS`` at the time it ran, so it can
    never be later than that today. A checkpoint row claiming a later cutoff is not a
    purge but a forgery, and trusting it would reclassify every missing anchor as
    purged — hiding exactly what this check exists to find.
    """
    retention = get_settings().audit_retention_days
    if retention <= 0:
        return None
    ceiling = datetime.now(UTC) - timedelta(days=retention)
    return session.scalar(
        select(func.max(AuditChainCheckpoint.cutoff)).where(AuditChainCheckpoint.cutoff <= ceiling)
    )


#: Rows `verify_chain` reads per query while it walks the chain.
_WALK_BATCH = 500
#: Rows the walk may hold that it read before their turn in the chain. Past this it looks the row
#: it wants up by hash instead, so the walk's memory does not grow with the history.
_WALK_WINDOW = 5_000
# The duplicated hashes held for the walk; past this many, every hash it reaches is checked.
_DUPLICATES_HELD = _WALK_WINDOW


@dataclass(frozen=True, slots=True)
class _Link:
    """A hashed row as the walk checks it: the payload is hashed when read, then dropped."""

    id: uuid.UUID
    occurred_at: datetime
    row_hash: str
    prev_hash: str | None
    recomputed: str
    claim: tuple[uuid.UUID, tuple[str | None, str | None]] | None


_LINK_COLUMNS = tuple(
    getattr(AuditEvent, name) for name in dict.fromkeys((*_HASH_FIELDS, "prev_hash", "row_hash"))
)
_NEWEST_FIRST = (AuditEvent.occurred_at.desc(), AuditEvent.id.desc())


def _link(row: Any) -> _Link:
    return _Link(
        row.id,
        row.occurred_at,
        row.row_hash,
        row.prev_hash,
        compute_row_hash(row, row.prev_hash),
        _scrub_claim(row),
    )


class _ChainRows:
    """The hashed audit rows, read newest first and handed to the walk in chain order.

    Rows are read ``batch`` at a time per action class, by keyset on ``(occurred_at, id)``, and
    merged. Chain order follows that order except where transactions overlapped, so a row read
    before the walk wants it is held until it does, up to ``window`` rows. A row not reached
    within the window (a long transaction's event, one deleted mid-walk, one outside the known
    classes) is looked up by its hash. Memory is a page per class plus the window, however long
    the chain.
    """

    def __init__(
        self, session: Session, batch: int | None = None, window: int | None = None
    ) -> None:
        batch = _WALK_BATCH if batch is None else batch
        window = _WALK_WINDOW if window is None else window
        if batch < 1:
            raise ValueError("a batch holds at least one row")
        if window < 1:
            raise ValueError("a window holds at least one row")
        self._session = session
        self._window = window
        self._held: dict[str, _Link] = {}
        # Reached by a lookup before the stream came to them.
        self._looked_up: set[uuid.UUID] = set()
        self._stream = heapq.merge(
            *(self._pages(action_class, batch) for action_class in AUDIT_ACTION_CLASSES),
            key=lambda link: (link.occurred_at, link.id),
            reverse=True,
        )

    def _pages(self, action_class: str, batch: int) -> Iterator[_Link]:
        query = (
            select(*_LINK_COLUMNS)
            .where(AuditEvent.action_class == action_class, AuditEvent.row_hash.isnot(None))
            .order_by(*_NEWEST_FIRST)
            .limit(batch)
        )
        page = self._session.execute(query).all()
        while page:
            yield from map(_link, page)
            if len(page) < batch:
                return
            last = page[-1]
            page = self._session.execute(
                query.where(
                    AuditEvent.occurred_at <= last.occurred_at,
                    or_(
                        AuditEvent.occurred_at < last.occurred_at,
                        AuditEvent.id < last.id,
                    ),
                )
            ).all()

    def get(self, row_hash: str) -> _Link | None:
        """The row with this hash, or ``None`` when no hashed row has it."""
        held = self._held.pop(row_hash, None)
        if held is not None:
            return held
        while len(self._held) < self._window:
            link = self._next()
            if link is None:
                break
            if link.row_hash == row_hash:
                return link
            self._held.setdefault(link.row_hash, link)
        found = self.every(row_hash, limit=1)
        if not found:
            return None
        self._looked_up.add(found[0].id)
        return found[0]

    def _next(self) -> _Link | None:
        """The next row of the stream that a lookup has not already handed out."""
        for link in self._stream:
            if link.id not in self._looked_up:
                return link
            self._looked_up.discard(link.id)
        return None

    def take(self, link: _Link) -> None:
        """Count a row found with `every` as handed out."""
        if self._held.pop(link.row_hash, None) is None:
            self._looked_up.add(link.id)

    def left_over(self) -> Iterator[_Link]:
        """The rows read or still to read that were never handed out, newest first."""
        yield from self._held.values()
        while (link := self._next()) is not None:
            yield link

    def every(self, row_hash: str, *, limit: int | None = None) -> list[_Link]:
        """Every row carrying this hash, newest first, as it is now."""
        query = select(*_LINK_COLUMNS).where(AuditEvent.row_hash == row_hash)
        rows = self._session.execute(query.order_by(*_NEWEST_FIRST).limit(limit))
        return [_link(row) for row in rows]


def verify_chain(session: Session, *, track: Collection[str] = ()) -> ChainVerification:
    """Walk the chain and report whether it holds (see `_verify_chain_once` for how).

    ``track`` names the row hashes whose chain position the caller needs (the anchored heads);
    only those land in ``positions``.

    A walk of a long chain takes a while and reads in several queries, so a purge, a scrub or a
    new event that commits in the middle of it can make a healthy chain look broken for that one
    pass: a row it expected has gone, or a scrubbed payload is read before its scrub event is.
    A break, or a row no link reaches, is therefore believed only if a second walk, on the state
    as it is then, finds it too. Tampering is still there the second time; a race is not.
    """
    tracked = frozenset(track)
    result = _verify_chain_once(session, track=tracked)
    if not result.ok:
        # No rollback: the caller may hold pending work, and each statement of the second walk
        # already reads what has committed by then (READ COMMITTED).
        result = _verify_chain_once(session, track=tracked)
    return result


def _holds(link: _Link, claims: Mapping[uuid.UUID, tuple[str | None, str | None]]) -> bool:
    """The row recomputes to its own hash, or to the residual a verified scrub vouches for."""
    return link.recomputed == link.row_hash or claims.get(link.id) == (
        link.row_hash,
        link.recomputed,
    )


def _verify_chain_once(
    session: Session, *, track: frozenset[str] = frozenset()
) -> ChainVerification:
    """Walk the chain by FOLLOWING its `prev_hash` links backward from the
    current head — not by sorting rows on `occurred_at`.

    `occurred_at` is `server_default=func.now()`, which in Postgres reflects a
    transaction's START time, not its commit time. Two transactions can begin in
    one order and commit — and therefore get chained by `_chain_pending_audit_events`
    — in the other. The chain LINKS are always correct (`_lock_chain_state`
    serializes their assignment to true commit order), so verification must
    trust the links, not a timestamp column that can disagree with them under
    overlapping transactions. An earlier version of this function sorted by
    `(occurred_at, id)` and reported false breaks under exactly that scenario.
    `occurred_at` only decides the order rows are read in (`_ChainRows`).

    A retention-purge checkpoint's `first_surviving_event_id` is the ONE row
    allowed to have a `prev_hash` that no longer names a live row (its
    `last_deleted_row_hash`) — matched by exact event id, so a tampered row
    cannot forge continuity by copying an unrelated checkpoint's hash. While the
    older rows are still there (a purge that has not finished) the walk goes on
    through them, and the first one missing is the end.

    Two hashed rows sharing a `row_hash` cannot both be genuine (the id is hashed), so reaching
    one is a break on the copy. A walk longer than the hashed rows counted when it began is going
    round a loop, and stops there as a break.

    A walk that ends without a break has reached every hashed row there was when it began, or the
    difference is `unreached_count`.
    """
    purge_cutoff = legitimate_purge_cutoff(session)
    current = AuditEvent.occurred_at >= purge_cutoff if purge_cutoff is not None else true()
    # One statement, so the rows counted are exactly those committed with or before this head.
    state_column = (
        select(column).where(AuditChainState.id == _STATE_ROW_ID).scalar_subquery()
        for column in (AuditChainState.head_hash, AuditChainState.head_event_id)
    )
    late_unhashed = _late_unhashed(current)
    head_hash, head_event_id, unhashed_count, late_count, hashed_count, current_count = (
        session.execute(
            select(
                *state_column,
                func.count().filter(AuditEvent.row_hash.is_(None)),
                func.count().filter(late_unhashed),
                func.count().filter(AuditEvent.row_hash.isnot(None)),
                func.count().filter(AuditEvent.row_hash.isnot(None), current),
            ).select_from(AuditEvent)
        ).one()
    )
    found_duplicates = list(
        session.scalars(
            select(AuditEvent.row_hash)
            .where(AuditEvent.row_hash.isnot(None))
            .group_by(AuditEvent.row_hash)
            .having(func.count() > 1)
            .limit(_DUPLICATES_HELD + 1)
        )
    )
    duplicates_overflow = len(found_duplicates) > _DUPLICATES_HELD
    duplicated = set(found_duplicates[:_DUPLICATES_HELD])
    by_hash = _ChainRows(session)
    boundary: dict[uuid.UUID, str] = {
        cp.first_surviving_event_id: cp.last_deleted_row_hash
        for cp in session.scalars(select(AuditChainCheckpoint))
        if cp.first_surviving_event_id is not None and cp.last_deleted_row_hash is not None
    }

    verified = 0
    verified_current = 0
    scrubbed = 0
    # Target id -> (its row_hash, its content's hash after the scrub), from the newest verified
    # scrub event. The walk runs newest-first and a scrub is always chained after its target, so
    # every claim is collected before the row it names is reached.
    scrub_claims: dict[uuid.UUID, tuple[str | None, str | None]] = {}
    verified_scrubs: list[VerifiedScrub] = []
    positions: dict[str, int] = {}
    first_break: ChainBreak | None = None
    # What a dangling pointer should be blamed on: initially the head itself.
    blame_id = head_event_id
    current_hash = head_hash
    past_boundary = False
    while current_hash is not None:
        if duplicates_overflow or current_hash in duplicated:
            candidates = by_hash.every(current_hash)
            if len(candidates) > 1:
                copy = next(
                    (c for c in candidates if not _holds(c, scrub_claims)),
                    candidates[-1],
                )
                first_break = ChainBreak(copy.id, copy.occurred_at, copy.prev_hash, copy.row_hash)
                break
            link = candidates[0] if candidates else None
            if link is not None:
                by_hash.take(link)
        else:
            link = by_hash.get(current_hash)
        if link is None and past_boundary:
            break
        if link is None:
            blamed = session.get(AuditEvent, blame_id) if blame_id is not None else None
            if blamed is not None:
                first_break = ChainBreak(blamed.id, blamed.occurred_at, current_hash, None)
            elif blame_id is not None:
                # The blamed row is gone too, with no checkpoint explaining it —
                # still a break, just one with no row left to read details from.
                first_break = ChainBreak(blame_id, None, current_hash, None)
            break
        if verified >= hashed_count or not _holds(link, scrub_claims):
            first_break = ChainBreak(link.id, link.occurred_at, link.prev_hash, link.row_hash)
            break
        if link.recomputed != link.row_hash:
            scrubbed += 1
        if link.claim is not None:
            target, hashes = link.claim
            scrub_claims.setdefault(target, hashes)
            verified_scrubs.append(VerifiedScrub(link.id, verified, target, *hashes))
        if link.row_hash in track:
            positions[link.row_hash] = verified
        verified += 1
        verified_current += purge_cutoff is None or link.occurred_at >= purge_cutoff
        blame_id = link.id
        current_hash = link.prev_hash  # None at the genuine genesis
        past_boundary = past_boundary or boundary.get(link.id) == link.prev_hash

    unreached = current_count - verified_current if first_break is None else None
    return ChainVerification(
        verified_count=verified,
        unverifiable_legacy_count=unhashed_count - late_count,
        chain_head_hash=head_hash,
        first_break=first_break,
        scrubbed_count=scrubbed,
        scrub_claims=scrub_claims,
        verified_scrubs=tuple(verified_scrubs),
        positions=positions,
        unreached_count=unreached,
        unreached_event_ids=(
            _unreached_ids(session, by_hash, head_hash, purge_cutoff) if unreached else ()
        ),
        late_unhashed_count=late_count,
        late_unhashed_event_ids=(
            tuple(
                session.scalars(
                    select(AuditEvent.id)
                    .where(late_unhashed)
                    .order_by(AuditEvent.occurred_at.desc(), AuditEvent.id.desc())
                    .limit(MAX_UNREACHED_REPORTED)
                )
            )
            if late_count
            else ()
        ),
    )


def _late_unhashed(current: Any) -> Any:
    """Unhashed events dated more than `_LEGACY_GRACE` after the chain started.

    The start is no later than the oldest hashed event left, nor than the cutoff of any purge
    that cut the chain, since that purge deleted hashed events older than it. A forged checkpoint
    can only move the start earlier, which reports more, never less. An event backdated to before
    the start still reads as history.
    """
    first_hashed = (
        select(func.min(AuditEvent.occurred_at))
        .where(AuditEvent.row_hash.isnot(None))
        .scalar_subquery()
    )
    first_cut = (
        select(func.min(AuditChainCheckpoint.cutoff))
        .where(AuditChainCheckpoint.last_deleted_row_hash.isnot(None))
        .scalar_subquery()
    )
    started = func.least(first_hashed, first_cut)
    return and_(
        AuditEvent.row_hash.is_(None), AuditEvent.occurred_at >= started + _LEGACY_GRACE, current
    )


def _unreached_ids(
    session: Session, rows: _ChainRows, head_hash: str | None, purge_cutoff: datetime | None
) -> tuple[uuid.UUID, ...]:
    """Name the rows a finished walk never asked for, leaving out those committed since it began.

    ``head_hash`` is where the walk started: the newer events lie between it and the head now.
    """
    found: list[_Link] = []
    for link in rows.left_over():
        if purge_cutoff is not None and link.occurred_at < purge_cutoff:
            break
        found.append(link)
        if len(found) >= MAX_UNREACHED_REPORTED + _MAX_APPENDED_LOOKUPS:
            break
    appended: set[str] = set()
    newer = session.scalar(
        select(AuditChainState.head_hash).where(AuditChainState.id == _STATE_ROW_ID)
    )
    while newer is not None and newer != head_hash:
        if newer in appended or len(appended) >= _MAX_APPENDED_LOOKUPS:
            return ()
        appended.add(newer)
        newer = session.scalar(
            select(AuditEvent.prev_hash).where(AuditEvent.row_hash == newer).limit(1)
        )
    named = (link.id for link in found if link.row_hash not in appended)
    return tuple(itertools.islice(named, MAX_UNREACHED_REPORTED))


#: The scrub event's action (ADR 0041 §9, 2026-11-08 amendment), and the entity it names.
SCRUB_ACTION = "audit_event.scrub"
SCRUB_ENTITY_TYPE = "audit_event"


def _scrub_claim(row: Any) -> tuple[uuid.UUID, tuple[str | None, str | None]] | None:
    if row.action != SCRUB_ACTION or row.entity_id is None or not isinstance(row.after, dict):
        return None
    return row.entity_id, (row.after.get("target_row_hash"), row.after.get("residual_hash"))


#: How far a purge may lower its cutoff to keep the deleted rows a prefix of the chain. Overlapping
#: transactions need seconds; past this the row is broken or forged and must not stop retention.
_MAX_CUTOFF_LOWERING = timedelta(days=1)


def _chain_closed_cutoff(session: Session, cutoff: datetime) -> datetime:
    """``cutoff``, lowered until no row it keeps comes before a row it deletes in the chain.

    ``occurred_at`` is a transaction's start, so where two transactions overlapped the chain can
    run against it. The rows spared go with the next purge. A row out of order by more than
    ``_MAX_CUTOFF_LOWERING`` (a clock set back by days, or a forged row) is deleted on time all the
    same, and verification may then report the gap it leaves.
    """
    newer, older = aliased(AuditEvent), aliased(AuditEvent)
    lowered = cutoff
    while True:
        earliest = session.scalar(
            select(func.min(newer.occurred_at))
            .join(older, newer.prev_hash == older.row_hash)
            .where(
                newer.occurred_at < lowered,
                newer.occurred_at >= cutoff - _MAX_CUTOFF_LOWERING,
                older.occurred_at >= lowered,
            )
        )
        if earliest is None:
            return lowered
        lowered = earliest


def _linked_boundary(
    session: Session, cutoff: datetime
) -> tuple[uuid.UUID, uuid.UUID, str | None] | None:
    """``(first surviving id, last deleted id, last deleted row_hash)``: the link a purge at
    ``cutoff`` cuts, or ``None`` when no surviving row is chained onto a deleted one."""
    survivor, deleted = aliased(AuditEvent), aliased(AuditEvent)
    row = session.execute(
        select(survivor.id, deleted.id, deleted.row_hash)
        .join(deleted, survivor.prev_hash == deleted.row_hash)
        .where(survivor.occurred_at >= cutoff, deleted.occurred_at < cutoff)
        .order_by(survivor.occurred_at, survivor.id)
        .limit(1)
    ).first()
    return None if row is None else (row[0], row[1], row[2])


def write_purge_checkpoint(session: Session, *, cutoff: datetime) -> AuditChainCheckpoint | None:
    """Record the chain boundary a retention purge is about to create.

    MUST be called, and its transaction committed, before any row is deleted, and the purge must
    then delete rows older than the **checkpoint's** ``cutoff``, which can be slightly earlier
    than the one asked for (`_chain_closed_cutoff`). ``None``, writing nothing, when there is
    nothing to purge.

    The boundary is the link the purge cuts, not the rows either side of the cutoff by time:
    events of one commit share an ``occurred_at``, so time order cannot say which is linked
    (#3070).

    When no chained event survives (an idle workspace, or a lowered ``AUDIT_RETENTION_DAYS``),
    the head is reset, so the chain restarts at genesis on the next write. If the head goes while
    chained events survive, it is left alone: those events are then unreachable, and that must
    read as a break, not as an empty chain.
    """
    cutoff = _chain_closed_cutoff(session, cutoff)
    deleted_count = (
        session.scalar(
            select(func.count()).select_from(AuditEvent).where(AuditEvent.occurred_at < cutoff)
        )
        or 0
    )
    if not deleted_count:
        return None
    boundary = _linked_boundary(session, cutoff)
    if boundary is None:
        # Under the lock no event can be chained onto a head this purge is about to delete.
        state = _lock_chain_state(session)
        boundary = _linked_boundary(session, cutoff)
    last_deleted_id: uuid.UUID | None = None
    last_deleted_hash: str | None = None
    first_surviving_id: uuid.UUID | None = None
    if boundary is not None:
        first_surviving_id, last_deleted_id, last_deleted_hash = boundary
    else:
        head = session.get(AuditEvent, state.head_event_id) if state.head_event_id else None
        survivors = session.scalar(
            select(
                exists().where(AuditEvent.occurred_at >= cutoff, AuditEvent.row_hash.isnot(None))
            )
        )
        if head is not None and not survivors:
            last_deleted_id, last_deleted_hash = head.id, head.row_hash
            state.head_hash = None
            state.head_event_id = None
    checkpoint = AuditChainCheckpoint(
        cutoff=cutoff,
        deleted_count=deleted_count,
        last_deleted_event_id=last_deleted_id,
        last_deleted_row_hash=last_deleted_hash,
        first_surviving_event_id=first_surviving_id,
        anchored=False,
    )
    session.add(checkpoint)
    session.flush([checkpoint])
    return checkpoint
