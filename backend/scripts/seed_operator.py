"""The prebuilt-image stack's seed: the operator's own sign-in and nothing else (#3104).

`seed_dev` is the contributor seed: a dev-bypass owner, probe fixtures and demo connections to
made-up hosts. The prebuilt-image stack ran it on every start, so anything an operator deleted
came back at the next restart, and the fake hosts held a worker when run. This seed creates
only the user row each allow-listed sign-in address resolves to, through the path a real
sign-in takes; who is an admin stays with `WORKSPACE_ADMIN_EMAILS`. Sample data comes from
`--profile demo` alone.
"""

from __future__ import annotations

from backend.app.core.config import get_settings
from backend.app.db.session import get_session
from backend.app.services import otp_service


def seed() -> list[str]:
    """Resolve (or create) the user for each allow-listed sign-in address; idempotent."""
    emails = sorted(get_settings().auth_otp_allowed_email_set)
    session = get_session()
    try:
        for email in emails:
            otp_service.resolve_or_create_user(session, email)
        session.commit()
    finally:
        session.close()
    return emails


if __name__ == "__main__":
    print(f"Seeded the operator sign-in: {len(seed())} address(es)")
