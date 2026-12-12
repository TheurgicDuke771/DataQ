"""`asset_owners.effective_owners` and its grant filter (ADR 0056 §3)."""

from __future__ import annotations

import uuid
from typing import Any

from backend.app.db.models import Asset, Connection, Suite, User
from backend.app.services import asset_owners


def _user(db: Any, email: str) -> User:
    user = User(id=uuid.uuid4(), aad_object_id=None, email=email)
    db.add(user)
    db.flush()
    return user


def _asset(db: Any) -> Asset:
    asset = Asset(namespace="snowflake://acct/RETAIL", name=f"t-{uuid.uuid4().hex[:6]}")
    db.add(asset)
    db.flush()
    return asset


def _suite(db: Any, asset: Asset, owner: User | None) -> Suite:
    maker = owner or _user(db, f"maker-{uuid.uuid4().hex[:6]}@acme.io")
    conn = Connection(
        name=f"c-{uuid.uuid4().hex[:8]}",
        type="snowflake",
        env="dev",
        config={},
        created_by=maker.id,
    )
    db.add(conn)
    db.flush()
    suite = Suite(
        name=f"s-{uuid.uuid4().hex[:6]}",
        connection_id=conn.id,
        asset_id=asset.id,
        created_by=owner.id if owner else None,
    )
    db.add(suite)
    db.flush()
    return suite


def test_every_source_in_one_call(db_session: Any) -> None:
    ada, bo, steward = (_user(db_session, f"{n}@acme.io") for n in ("ada", "bo", "steward"))
    explicit, derived, ownerless, bare = (_asset(db_session) for _ in range(4))
    explicit.owner_user_id = steward.id
    _suite(db_session, explicit, ada)
    a1 = _suite(db_session, derived, ada)
    a2 = _suite(db_session, derived, ada)
    b1 = _suite(db_session, derived, bo)
    _suite(db_session, ownerless, None)

    owners = asset_owners.effective_owners(db_session, [explicit, derived, ownerless, bare])

    assert owners[explicit.id].source == "asset"
    assert [u.id for u in owners[explicit.id].owners] == [steward.id]
    assert owners[derived.id].source == "suite"
    assert [u.email for u in owners[derived.id].owners] == ["ada@acme.io", "bo@acme.io"]
    assert owners[derived.id].suites_by_owner == {ada.id: {a1.id, a2.id}, bo.id: {b1.id}}
    assert owners[ownerless.id].source == "none" and owners[ownerless.id].owners == []
    assert owners[bare.id].source == "none"


def test_visible_to_names_owners_through_viewable_suites_and_counts_the_rest(
    db_session: Any,
) -> None:
    ada, bo = _user(db_session, "ada2@acme.io"), _user(db_session, "bo2@acme.io")
    asset = _asset(db_session)
    a1, a2, b1 = (_suite(db_session, asset, u) for u in (ada, ada, bo))
    owners = asset_owners.effective_owners(db_session, [asset])[asset.id]

    named, withheld = owners.visible_to({a1.id})
    assert ([u.id for u in named], withheld) == ([ada.id], 2)
    named, withheld = owners.visible_to(set())
    assert (named, withheld) == ([], 3)
    named, withheld = owners.visible_to({a1.id, a2.id, b1.id})
    assert ({u.id for u in named}, withheld) == ({ada.id, bo.id}, 0)


def test_the_explicit_owner_is_never_withheld(db_session: Any) -> None:
    steward = _user(db_session, "steward2@acme.io")
    asset = _asset(db_session)
    asset.owner_user_id = steward.id
    _suite(db_session, asset, _user(db_session, "hidden@acme.io"))
    owners = asset_owners.effective_owners(db_session, [asset])[asset.id]
    named, withheld = owners.visible_to(set())
    assert ([u.id for u in named], withheld) == ([steward.id], 0)


def test_an_explicit_owner_that_no_longer_loads_falls_back_to_suite_owners(
    db_session: Any,
) -> None:
    ada = _user(db_session, "ada-fallback@acme.io")
    asset = _asset(db_session)
    _suite(db_session, asset, ada)
    with db_session.no_autoflush:  # a dangling owner id the FK would otherwise refuse
        asset.owner_user_id = uuid.uuid4()
        owners = asset_owners.effective_owners(db_session, [asset])

    assert owners[asset.id].source == "suite"
    assert [u.id for u in owners[asset.id].owners] == [ada.id]
