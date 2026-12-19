"""The prebuilt-image stack's seed: the operator's own sign-in and nothing else (#3104).

`seed_dev` is the contributor seed: a dev-bypass owner, probe fixtures and demo connections to
made-up hosts. The prebuilt-image stack ran it on every start, so anything an operator deleted
came back at the next restart, and the fake hosts held a worker when run. This seed creates
the user row a first sign-in would, for each allow-listed address that passes the sign-in
membership gate and has no row yet. An existing row is never touched: a restart must not
promote an offboarded admin back, nor stamp everyone's last-seen time. Sample data comes from
`--profile demo` alone.
"""

from __future__ import annotations

from sqlalchemy import func, select

from backend.app.core.config import get_settings
from backend.app.db.models import User
from backend.app.db.session import get_session
from backend.app.services import otp_service


def seed() -> list[str]:
    """Create the user for each eligible allow-listed address that has none; return those."""
    created: list[str] = []
    session = get_session()
    try:
        for email in sorted(get_settings().auth_otp_allowed_email_set):
            exists = session.scalar(select(User.id).where(func.lower(User.email) == email))
            if exists is None and otp_service.is_signup_eligible(session, email):
                otp_service.resolve_or_create_user(session, email)
                created.append(email)
        session.commit()
    finally:
        session.close()
    return created


if __name__ == "__main__":
    print(f"Seeded the operator sign-in: {len(seed())} new user(s)")
