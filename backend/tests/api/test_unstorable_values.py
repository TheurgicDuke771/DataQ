"""Values JSON text can spell and Postgres cannot store are a 422 naming the field, never a 500."""

from __future__ import annotations

import json
from typing import Any

import pytest

from backend.app.api.v1._base import ApiModel
from backend.tests.api.test_nul_rejection import _suite_id, client  # noqa: F401 — the fixture

_BETWEEN = {
    "name": "c",
    "expectation_type": "expect_column_values_to_be_between",
    "config": {"column": "AMOUNT", "max_value": "@"},
}
_NOT_NULL = {
    "name": "c",
    "expectation_type": "expect_column_values_to_not_be_null",
    "config": {"column": "AMOUNT"},
}


def _raw(body: dict[str, Any], literal: str) -> str:
    """``body`` with its ``"@"`` replaced: the test client refuses to encode these values itself."""
    return json.dumps(body).replace('"@"', literal)


@pytest.mark.parametrize(
    ("literal", "reason"),
    [
        ("NaN", "NaN and infinity"),
        ("1e400", "NaN and infinity"),
        ("-Infinity", "NaN and infinity"),
        (r'"\ud800"', "unpaired surrogate"),
    ],
)
@pytest.mark.parametrize(
    ("path", "body", "field"),
    [
        ("/checks", _BETWEEN, "config.max_value"),
        ("/checks/dryrun", {k: v for k, v in _BETWEEN.items() if k != "name"}, "config.max_value"),
        ("/checks", {**_NOT_NULL, "fail_threshold": "@"}, "fail_threshold"),
        ("/checks", {**_NOT_NULL, "name": "@"}, "name"),
        ("/checks", {**_NOT_NULL, "kind": "@"}, "kind"),
    ],
    ids=["config", "dry-run config", "threshold", "name", "kind"],
)
def test_an_unstorable_value_is_a_422_naming_the_field(
    client: Any,  # noqa: F811
    db_session: Any,
    path: str,
    body: dict[str, Any],
    field: str,
    literal: str,
    reason: str,
) -> None:
    sid = _suite_id(client, db_session)
    resp = client.post(
        f"/api/v1/suites/{sid}{path}",
        content=_raw(body, literal),
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code == 422, resp.text
    (error,) = resp.json()["error"]["detail"]["errors"]
    assert error["msg"].startswith(f"Value error, {field}: {reason}")


def test_a_response_holding_a_nan_is_still_served() -> None:
    """The gate is on request bodies only: a stored or computed NaN must not turn a read into a
    500."""

    class Out(ApiModel):
        value: float

    assert Out.model_validate({"value": float("nan")}).model_dump_json() == '{"value":null}'
