"""The prebuilt-image stack seeds the operator's sign-in and nothing else (#3104)."""

from __future__ import annotations

import datetime as dt
import re
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select

from backend.app.core.config import Settings
from backend.app.db.models import Connection, Suite, User
from backend.app.services import otp_service
from backend.scripts import seed_operator

_MAILER: dict[str, Any] = {
    "auth_email_smtp_host": "mailpit",
    "auth_email_username": "dataq-local",
    "auth_email_from": "dataq@dataq.local",
    "auth_email_password_secret_name": "dataq-local-smtp",
}
_COMPOSE = (Path(__file__).resolve().parents[3] / "docker-compose.ghcr.yml").read_text()


class _Borrowed:
    """The test's session, handed to the seed without letting it close it."""

    def __init__(self, session: Any) -> None:
        self._session = session

    def __getattr__(self, name: str) -> Any:
        return getattr(self._session, name)

    def close(self) -> None:
        return None


@pytest.fixture
def seeded(db_session: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    settings = Settings(
        **_MAILER,
        auth_otp_allowed_emails="Ada@Acme.io, grace@acme.io",
        workspace_admin_emails="ada@acme.io",
    )
    monkeypatch.setattr(seed_operator, "get_settings", lambda: settings)
    monkeypatch.setattr(seed_operator, "get_session", lambda: _Borrowed(db_session))
    return db_session


def _counts(session: Any) -> tuple[int, int]:
    return (
        session.scalar(select(func.count()).select_from(Suite)),
        session.scalar(select(func.count()).select_from(Connection)),
    )


def test_each_allow_listed_address_gets_its_user_and_nothing_else_is_created(seeded: Any) -> None:
    before = _counts(seeded)
    assert seed_operator.seed() == ["ada@acme.io", "grace@acme.io"]
    emails = set(seeded.scalars(select(User.email).where(User.email.like("%@acme.io"))))
    assert emails == {"ada@acme.io", "grace@acme.io"}
    assert _counts(seeded) == before


def test_a_restart_leaves_existing_users_alone(seeded: Any) -> None:
    """A restart must not promote an offboarded admin back or stamp a last-seen time."""
    seed_operator.seed()
    ada = seeded.scalars(select(User).where(User.email == "ada@acme.io")).one()
    ada.role = "viewer"
    ada.last_seen_at = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)
    seeded.flush()
    assert seed_operator.seed() == []
    seeded.refresh(ada)
    assert (ada.role, ada.last_seen_at) == ("viewer", dt.datetime(2026, 1, 1, tzinfo=dt.UTC))
    rows = seeded.scalar(select(func.count()).select_from(User).where(User.email == "ada@acme.io"))
    assert rows == 1


def test_an_address_the_membership_gate_refuses_gets_no_user(
    seeded: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        otp_service, "is_signup_eligible", lambda _db, email: email != "ada@acme.io"
    )
    assert seed_operator.seed() == ["grace@acme.io"]
    assert seeded.scalar(select(User.id).where(User.email == "ada@acme.io")) is None


def test_the_prebuilt_image_stack_runs_this_seed_not_the_contributor_seed() -> None:
    match = re.search(r"^  migrate:\n((?:    .*\n|\n| *#.*\n)*)", _COMPOSE, re.MULTILINE)
    assert match
    command = next(line for line in match.group(1).splitlines() if "command:" in line)
    assert "backend.scripts.seed_operator" in command
    assert "seed_dev" not in command
