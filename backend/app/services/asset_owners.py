"""An asset's effective owners (ADR 0056 §3): its explicit owner, else the owners of the suites
anchored to it. Derived at read time and never written back, so a suite's ownership transfer
moves the derived owners at once."""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from typing import Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.app.db.models import Asset, Suite, User

#: `asset`: the explicit `owner_user_id`. `suite`: derived from the anchored suites' owners.
#: `none`: nobody is recorded, which is never a default person.
OwnerSource = Literal["asset", "suite", "none"]


@dataclass(frozen=True)
class EffectiveOwners:
    source: OwnerSource
    #: Every effective owner, unfiltered by the reader's grants.
    owners: list[User] = field(default_factory=list)
    #: For a derived owner, the suites they own on this asset; empty for the explicit owner.
    suites_by_owner: dict[uuid.UUID, set[uuid.UUID]] = field(default_factory=dict)

    def visible_to(self, visible_suite_ids: Collection[uuid.UUID]) -> tuple[list[User], int]:
        """The owners a reader may be told about, and how many owned suites were withheld.

        The explicit owner is asset metadata and workspace-visible. A derived owner is named
        only through a suite the reader can view (ADR 0037); each owned suite they cannot
        view is counted instead.
        """
        if self.source != "suite":
            return list(self.owners), 0
        owned = set().union(*self.suites_by_owner.values()) if self.suites_by_owner else set()
        named = [
            u for u in self.owners if self.suites_by_owner.get(u.id, set()) & set(visible_suite_ids)
        ]
        return named, len(owned - set(visible_suite_ids))


def effective_owners(session: Session, assets: Sequence[Asset]) -> dict[uuid.UUID, EffectiveOwners]:
    """Each asset's effective owners, keyed by asset id, in at most two queries."""
    explicit = {a.id: a.owner_user_id for a in assets if a.owner_user_id is not None}
    # Every asset, not only those without an explicit owner: one whose owner no longer loads
    # falls back to its suites' owners below.
    derived_for = [a.id for a in assets]
    suites_by_owner: dict[uuid.UUID, dict[uuid.UUID, set[uuid.UUID]]] = defaultdict(
        lambda: defaultdict(set)
    )
    if derived_for:
        rows = session.execute(
            select(Suite.asset_id, Suite.created_by, Suite.id).where(
                Suite.asset_id.in_(derived_for), Suite.created_by.is_not(None)
            )
        )
        for asset_id, owner_id, suite_id in rows:
            suites_by_owner[asset_id][owner_id].add(suite_id)
    user_ids = set(explicit.values()) | {
        owner_id for owners in suites_by_owner.values() for owner_id in owners
    }
    users = (
        {u.id: u for u in session.scalars(select(User).where(User.id.in_(user_ids)))}
        if user_ids
        else {}
    )

    result: dict[uuid.UUID, EffectiveOwners] = {}
    for asset in assets:
        owner_id = explicit.get(asset.id)
        if owner_id is not None and owner_id in users:
            result[asset.id] = EffectiveOwners(source="asset", owners=[users[owner_id]])
            continue
        by_owner = {
            uid: suite_ids
            for uid, suite_ids in suites_by_owner.get(asset.id, {}).items()
            if uid in users
        }
        if not by_owner:
            result[asset.id] = EffectiveOwners(source="none")
            continue
        owners = sorted((users[uid] for uid in by_owner), key=lambda u: (u.email, u.id))
        result[asset.id] = EffectiveOwners(
            source="suite", owners=owners, suites_by_owner=dict(by_owner)
        )
    return result
