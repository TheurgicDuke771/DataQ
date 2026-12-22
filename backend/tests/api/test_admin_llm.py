"""Admin LLM config endpoints + the invocation read surface (ADR 0042)."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from backend.app.core.secrets import get_secret_store
from backend.app.db.models import AuditEvent, User
from backend.app.db.session import get_db
from backend.app.main import app
from backend.app.services import llm_service
from backend.tests.support.fake_secret_store import FakeSecretStore


class _ReachableProvider:
    model = "fake"

    def complete(self, *_a: Any, **_kw: Any) -> Any:
        from backend.app.llm.base import LLMResult

        return LLMResult(text="ok", input_tokens=1, output_tokens=1)


@pytest.fixture(autouse=True)
def _reachable_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    """`PUT /admin/llm` live-tests an enabled provider first (#1927); no endpoint here exists."""
    monkeypatch.setattr(llm_service, "_provider_from", lambda **_kw: _ReachableProvider())


@pytest.fixture
def store() -> FakeSecretStore:
    return FakeSecretStore()


@pytest.fixture
def client(db_session: Any, store: FakeSecretStore) -> Iterator[TestClient]:
    app.dependency_overrides[get_db] = lambda: db_session
    app.dependency_overrides[get_secret_store] = lambda: store
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


_BODY = {
    "provider": "openai_compatible",
    "model": "qwen2.5:3b",
    "base_url": "http://ollama.local/v1",
    "api_key": "sk-1",
    "structured_output": "prompt_json",
    "enabled": True,
}


def test_get_unconfigured_reads_configured_false(client: TestClient) -> None:
    resp = client.get("/api/v1/admin/llm")
    assert resp.status_code == 200
    body = resp.json()
    assert body["configured"] is False
    assert body["enabled"] is False


def test_put_then_get_round_trip_never_returns_the_key(
    client: TestClient, db_session: Any, store: FakeSecretStore
) -> None:
    resp = client.put("/api/v1/admin/llm", json=_BODY)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["configured"] is True
    assert body["has_credential"] is True
    assert "sk-1" not in resp.text
    assert "api_key_secret_ref" not in body
    read = client.get("/api/v1/admin/llm")
    assert "sk-1" not in read.text
    event = db_session.query(AuditEvent).filter(AuditEvent.action == "llm_setting.update").one()
    assert "sk-1" not in str(event.after)


def test_put_destination_move_without_key_is_422(client: TestClient) -> None:
    seeded = client.put("/api/v1/admin/llm", json=_BODY)
    assert seeded.status_code == 200
    moved = {**_BODY, "base_url": "http://evil.example/v1"}
    moved.pop("api_key")
    resp = client.put("/api/v1/admin/llm", json=moved)
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "llm_config_invalid"


def test_unknown_field_is_422(client: TestClient) -> None:
    resp = client.put("/api/v1/admin/llm", json={**_BODY, "target_override": "x"})
    assert resp.status_code == 422


def test_non_admin_is_403_on_all_admin_llm_routes(
    client: TestClient, as_role: Callable[..., tuple[Any, dict[str, str]]]
) -> None:
    _, headers = as_role("member")
    got = client.get("/api/v1/admin/llm", headers=headers)
    put = client.put("/api/v1/admin/llm", json=_BODY, headers=headers)
    probe = client.post("/api/v1/admin/llm/test", json=_BODY, headers=headers)
    assert (got.status_code, put.status_code, probe.status_code) == (403, 403, 403)


def test_llm_test_endpoint_reports_without_persisting(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        llm_service,
        "test_settings",
        lambda _db, *, draft, secret_store, actor: {
            "ok": True,
            "model": draft.model,
            "latency_ms": 5,
        },
    )
    resp = client.post("/api/v1/admin/llm/test", json=_BODY)
    assert resp.status_code == 200
    assert resp.json()["ok"] is True
    assert llm_service.get_settings_row(db_session) is None


def test_llm_test_endpoint_records_an_invocation_row_through_the_real_route(
    client: TestClient,
    db_session: Any,
    monkeypatch: pytest.MonkeyPatch,
    as_role: Callable[..., tuple[Any, dict[str, str]]],
) -> None:
    """#1773: exercised through the real HTTP route (only the provider call
    itself is stubbed), not just the service function directly — proves the
    route actually passes `current_user` through to `test_settings`.
    """
    from backend.app.db.models import LlmInvocation
    from backend.app.llm.base import LLMResult

    admin, headers = as_role("admin")

    class _FakeProvider:
        model = "fake"

        def complete(self, *_a: Any, **_kw: Any) -> LLMResult:
            return LLMResult(text="ok", input_tokens=3, output_tokens=1)

    monkeypatch.setattr(llm_service, "_provider_from", lambda **_kw: _FakeProvider())
    resp = client.post("/api/v1/admin/llm/test", json=_BODY, headers=headers)
    assert resp.status_code == 200, resp.text
    (invocation,) = db_session.query(LlmInvocation).filter_by(kind="ping").all()
    assert invocation.status == "succeeded"
    assert invocation.requested_by_user_id == admin.id


def test_llm_test_passes_a_reasoning_model_that_answers_only_with_thinking(
    client: TestClient,
    db_session: Any,
    monkeypatch: pytest.MonkeyPatch,
    as_role: Callable[..., tuple[Any, dict[str, str]]],
) -> None:
    """A reasoning model (gpt-oss on Databricks) spends the probe's 16 tokens thinking and returns
    no answer text; the endpoint authenticated and answered, so Test must not report a broken
    provider for a correctly configured one."""
    from backend.app.db.models import LlmInvocation
    from backend.app.llm.base import LLMOutputInvalidError

    _admin, headers = as_role("admin")

    class _Reasoner:
        model = "databricks-gpt-oss-20b"

        def complete(self, *_a: Any, **_kw: Any) -> Any:
            raise LLMOutputInvalidError("LLM response has no answer text")

    monkeypatch.setattr(llm_service, "_provider_from", lambda **_kw: _Reasoner())
    resp = client.post("/api/v1/admin/llm/test", json=_BODY, headers=headers)
    assert resp.status_code == 200, resp.text
    assert resp.json()["ok"] is True and resp.json()["reply_chars"] == 0
    (invocation,) = db_session.query(LlmInvocation).filter_by(kind="ping").all()
    assert invocation.status == "succeeded"


def test_posture_llm_row_flips_with_config(client: TestClient) -> None:
    def _llm_row(payload: dict[str, Any]) -> dict[str, Any]:
        transfers: list[dict[str, Any]] = payload["external_transfers"]
        return next(t for t in transfers if t["name"] == "llm_intelligence")

    before = _llm_row(client.get("/api/v1/admin/deployment").json())
    assert before["enabled"] is False
    saved = client.put("/api/v1/admin/llm", json=_BODY)
    assert saved.status_code == 200
    after = _llm_row(client.get("/api/v1/admin/deployment").json())
    assert after["enabled"] is True
    assert "qwen2.5:3b" in after["detail"]
    # Check suggestions send real values from non-sensitive columns; the disclosure must
    # say so rather than call them aggregates (#2826).
    assert "five most frequent values" in after["detail"]
    assert "masked aggregate" not in after["detail"]


def test_cortex_round_trip_reports_its_connection_and_in_warehouse_posture(
    client: TestClient, db_session: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from backend.app.db.models import Connection

    monkeypatch.setattr(llm_service, "_cortex_provider", lambda *_a, **_kw: _ReachableProvider())

    owner = User(id=uuid.uuid4(), email=f"sf-{uuid.uuid4().hex[:6]}@example.com", role="admin")
    conn = Connection(
        id=uuid.uuid4(),
        name="sf",
        type="snowflake",
        env="dev",
        config={"account": "a", "user": "u", "warehouse": "W", "database": "D"},
        secret_ref="conn-sf",
        created_by=owner.id,
    )
    db_session.add(owner)
    db_session.flush()
    db_session.add(conn)
    db_session.commit()
    body = {
        "provider": "snowflake_cortex",
        "model": "llama3.1-70b",
        "connection_id": str(conn.id),
        "structured_output": "native",
    }

    resp = client.put("/api/v1/admin/llm", json=body)
    assert resp.status_code == 200, resp.text
    read = client.get("/api/v1/admin/llm").json()
    assert (read["provider"], read["connection_id"], read["has_credential"]) == (
        "snowflake_cortex",
        str(conn.id),
        True,
    )
    transfers = client.get("/api/v1/admin/deployment").json()["external_transfers"]
    detail = next(t for t in transfers if t["name"] == "llm_intelligence")["detail"]
    assert "Snowflake Cortex" in detail and "cross-region" in detail


# ── invocation read surface ──────────────────────────────────────────────────


def _invocation(db_session: Any, requested_by: User) -> Any:
    from backend.app.db.models import LlmInvocation

    invocation = LlmInvocation(kind="ping", requested_by_user_id=requested_by.id)
    db_session.add(invocation)
    db_session.commit()
    return invocation


def test_invocation_visible_to_requester_and_admin_404_others(
    client: TestClient,
    db_session: Any,
    as_role: Callable[..., tuple[Any, dict[str, str]]],
) -> None:
    requester, requester_headers = as_role("member")
    _, other_headers = as_role("member")
    _, admin_headers = as_role("admin")
    invocation = _invocation(db_session, requester)
    url = f"/api/v1/llm/invocations/{invocation.id}"
    as_requester = client.get(url, headers=requester_headers)
    as_admin = client.get(url, headers=admin_headers)
    as_other = client.get(url, headers=other_headers)
    missing = client.get(f"/api/v1/llm/invocations/{uuid.uuid4()}")
    assert (as_requester.status_code, as_admin.status_code) == (200, 200)
    # no-leak: someone else's invocation reads exactly like an absent one
    assert (as_other.status_code, missing.status_code) == (404, 404)
