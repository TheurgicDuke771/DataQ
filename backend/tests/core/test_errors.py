"""`jsonable_errors` — the validation-envelope sanitizer (#371)."""

import json
from typing import Any

import pytest

from backend.app.core.errors import error_envelope, jsonable_errors


def _dumps(value: Any) -> bytes:
    """As `JSONResponse` renders: raises if anything the response cannot carry survives."""
    return json.dumps(value, ensure_ascii=False, allow_nan=False).encode()


def test_plain_scalars_pass_through() -> None:
    for value in (None, "s", 7, 1.5, True):
        assert jsonable_errors(value) == value
    _dumps(jsonable_errors({"a": [1, "x", None, False]}))


def test_exception_object_in_ctx_is_stringified() -> None:
    err = {
        "type": "value_error",
        "loc": ("body",),
        "msg": "Value error, NUL not allowed",
        "input": {"name": "evil-\x00"},
        "ctx": {"error": ValueError("NUL not allowed")},
    }
    out = jsonable_errors([err])
    _dumps(out)
    assert out[0]["ctx"]["error"] == "NUL not allowed"
    assert out[0]["loc"] == ["body"]  # tuple → list


def test_sets_and_nonstring_keys_are_coerced() -> None:
    out = jsonable_errors({1: {"s": {frozenset({"a"})}}, "b": (2, 3)})
    _dumps(out)
    assert out["1"]["s"] == [["a"]]
    assert out["b"] == [2, 3]


def test_arbitrary_object_is_stringified() -> None:
    class Weird:
        def __str__(self) -> str:
            return "weird!"

    out = jsonable_errors({"x": Weird()})
    _dumps(out)
    assert out == {"x": "weird!"}


@pytest.mark.parametrize(
    ("value", "shown"),
    [
        (float("nan"), "nan"),
        (float("inf"), "inf"),
        (float("-inf"), "-inf"),
        ("\ud800", "\\ud800"),
        (ValueError("\udfff"), "\\udfff"),
    ],
)
def test_a_value_no_response_can_carry_is_spelled_out(value: object, shown: str) -> None:
    out = jsonable_errors([{"input": value}])
    _dumps(out)
    assert out == [{"input": shown}]


def test_the_envelope_is_encodable_whatever_it_quotes() -> None:
    """`DataQError` carries caller values in its message and detail, not only pydantic's errors."""
    body = error_envelope("x", "kind '\ud800' 🦄", {"\ud800": float("nan"), "ok": [1.5, "é"]})
    _dumps(body)
    assert body["error"]["message"] == "kind '\\ud800' 🦄"
    assert body["error"]["detail"] == {"\\ud800": "nan", "ok": [1.5, "é"]}
