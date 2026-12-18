"""A real, single-use database for tests the shared fixture cannot express.

`db_session` reads through its own uncommitted transaction, so it cannot answer
"did this commit?", and it runs as an owner, so it cannot answer "does this
`REVOKE` hold?". Four tests grew their own copy of this create-use-drop dance;
this is the one copy.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from sqlalchemy import Table, create_engine, text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import Session, sessionmaker

from backend.app.db.models import Base
from backend.tests.conftest import TEST_DATABASE_URL

#: Postgres truncates identifiers past 63 bytes, so two long names could still meet.
_MAX_IDENTIFIER = 63


def per_worker_name(name: str) -> str:
    """`name` suffixed with the xdist worker (`<name>_gw3`), unchanged outside xdist.

    Databases and roles are cluster-wide. Under `--dist load` two workers can set up the same
    module at once, and a fixed name makes them drop and create each other's database or role.
    """
    worker = os.environ.get("PYTEST_XDIST_WORKER")
    scoped = f"{name}_{worker}" if worker else name
    if len(scoped.encode()) > _MAX_IDENTIFIER:
        raise ValueError(f"scratch name {scoped!r} is longer than {_MAX_IDENTIFIER} bytes")
    return scoped


def _admin_engine() -> Any:
    assert TEST_DATABASE_URL is not None  # guarded by the skip in `scratch_engine`
    return create_engine(TEST_DATABASE_URL, isolation_level="AUTOCOMMIT")


@contextmanager
def scratch_engine(name: str, *, tables: list[Table] | None = None) -> Iterator[Any]:
    """Create `name`, yield an engine bound to it, drop it afterwards.

    `tables` limits what is created; omit it for the whole schema.
    """
    if not TEST_DATABASE_URL:
        pytest.skip("needs TEST_DATABASE_URL")
    name = per_worker_name(name)
    admin = _admin_engine()
    try:
        with admin.connect() as conn:
            try:
                conn.execute(text(f'DROP DATABASE IF EXISTS "{name}"'))
                conn.execute(text(f'CREATE DATABASE "{name}"'))
            except ProgrammingError as exc:  # pragma: no cover — permission-dependent
                pytest.skip(f"cannot create a scratch database: {exc}")
    finally:
        admin.dispose()

    base = TEST_DATABASE_URL.rsplit("/", 1)[0]
    engine = create_engine(f"{base}/{name}")
    try:
        Base.metadata.create_all(engine, tables=tables)
        yield engine
    finally:
        engine.dispose()
        admin = _admin_engine()
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}"'))
        admin.dispose()


@contextmanager
def scratch_session(name: str, *, tables: list[Table] | None = None) -> Iterator[Session]:
    """`scratch_engine`, already opened as one session."""
    with scratch_engine(name, tables=tables) as engine:
        session = sessionmaker(bind=engine)()
        try:
            yield session
        finally:
            session.close()
