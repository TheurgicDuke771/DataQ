"""Up/down test for `82095b409568_add_incident_owner_notifications_capped` (ADR 0056)."""

from __future__ import annotations

from typing import Any

from sqlalchemy import text

from backend.tests.support.migrations import load_migration, migration_ops

_FILE = "82095b409568_add_incident_owner_notifications_capped.py"


def _has_column(db: Any) -> bool:
    found = db.scalar(
        text(
            "SELECT count(*) FROM information_schema.columns WHERE table_schema = "
            "current_schema() AND table_name = 'incidents' "
            "AND column_name IN ('owner_notifications_sent', 'owner_notifications_capped')"
        )
    )
    assert found in (0, 2), "the two counts are added and dropped together"
    return bool(found)


def test_revision_chain() -> None:
    module = load_migration(_FILE)
    assert (module.revision, module.down_revision) == ("82095b409568", "84d03ba37c54")


def test_down_up_and_a_rerun(db_session: Any) -> None:
    module = load_migration(_FILE)
    with migration_ops(db_session.connection()):
        module.downgrade()
        assert not _has_column(db_session)
        module.upgrade()
        module.upgrade()  # re-runnable after a partial apply
    assert _has_column(db_session)
