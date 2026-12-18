"""#3098: a profile whose connection credential is gone from the secret store says so."""

from __future__ import annotations

import uuid

import pytest

from backend.app.db.models import Connection
from backend.app.services import profile_service
from backend.app.services.failure_classifier import MISSING_CREDENTIAL_MESSAGE
from backend.tests.support.fake_secret_store import FakeSecretStore


def _conn(conn_type: str, config: dict[str, object]) -> Connection:
    return Connection(
        id=uuid.uuid4(),
        name=f"{conn_type}-gone",
        type=conn_type,
        env="dev",
        config=config,
        secret_ref=f"conn-{conn_type}-gone",
        created_by=uuid.uuid4(),
    )


def test_a_sql_profile_names_the_missing_credential() -> None:
    conn = _conn("postgres", {"host": "db.internal", "database": "warehouse", "user": "reader"})
    with pytest.raises(profile_service.ProfileFailedError) as exc_info:
        profile_service.profile_table(
            conn,
            table="orders",
            schema="retail",
            columns=["id"],
            top_n=5,
            secret_store=FakeSecretStore(),
        )
    assert exc_info.value.message == MISSING_CREDENTIAL_MESSAGE


def test_a_file_profile_names_the_missing_credential() -> None:
    conn = _conn("s3", {"bucket": "landing", "region": "us-east-1", "access_key_id": "AKIAX"})
    with pytest.raises(profile_service.ProfileFailedError) as exc_info:
        profile_service.profile_file(
            conn,
            path="sales/orders.csv",
            file_format="csv",
            columns=["id"],
            top_n=5,
            secret_store=FakeSecretStore(),
        )
    assert exc_info.value.message == MISSING_CREDENTIAL_MESSAGE
