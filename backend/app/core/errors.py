import math
from typing import Any

from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException as StarletteHTTPException

from backend.app.core.logging import get_logger

logger = get_logger(__name__)


class ErrorBody(BaseModel):
    code: str
    message: str
    detail: dict[str, Any] = Field(default_factory=dict)


class ErrorResponse(BaseModel):
    error: ErrorBody


class DataQError(Exception):
    status_code: int = status.HTTP_500_INTERNAL_SERVER_ERROR
    code: str = "internal_error"

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        status_code: int | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        if code is not None:
            self.code = code
        if status_code is not None:
            self.status_code = status_code
        self.detail: dict[str, Any] = detail or {}


class SafeMonitorError(Exception):
    """Marker: ``str(exc)`` is DataQ-authored and safe to persist verbatim (#900)."""


def error_envelope(code: str, message: str, detail: dict[str, Any] | None = None) -> dict[str, Any]:
    """The one shape of an error body. It quotes what the caller sent, so it is made encodable here:
    a body that fails to encode turns the 4xx into a 500."""
    return ErrorResponse(
        error=ErrorBody(
            code=code, message=_encodable(message), detail=jsonable_errors(detail or {})
        )
    ).model_dump()


async def _dataq_error_handler(_request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, DataQError)
    logger.warning("dataq_error", code=exc.code, message=exc.message, status=exc.status_code)
    return JSONResponse(
        status_code=exc.status_code,
        content=error_envelope(exc.code, exc.message, exc.detail),
    )


async def _http_exception_handler(_request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, StarletteHTTPException)
    return JSONResponse(
        status_code=exc.status_code,
        content=error_envelope("http_error", str(exc.detail)),
    )


def _encodable(text: str) -> str:
    """``text`` with an unpaired surrogate, which UTF-8 cannot carry, spelled as its escape."""
    return text.encode("utf-8", "backslashreplace").decode()


def jsonable_errors(value: Any) -> Any:
    """Coerce a Pydantic error structure to JSON-safe types. `exc.errors()` is
    not JSON-clean: `ctx` can carry live exception objects (e.g. the ValueError
    a model_validator raised) and `input` echoes the raw payload, which can hold
    non-JSON scalars (#371), NaN and infinity among them. Stringify anything that
    isn't plainly serializable.
    """
    if isinstance(value, str):
        return _encodable(value)
    if value is None or isinstance(value, (int, bool)):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    if isinstance(value, dict):
        return {_encodable(str(k)): jsonable_errors(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [jsonable_errors(v) for v in value]
    return _encodable(str(value))


async def _validation_exception_handler(_request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, RequestValidationError)
    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        content=error_envelope(
            "validation_error",
            "Request validation failed",
            {"errors": exc.errors()},
        ),
    )


async def _unhandled_exception_handler(_request: Request, exc: Exception) -> JSONResponse:
    logger.exception("unhandled_exception", error_type=type(exc).__name__)
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content=error_envelope("internal_error", "Internal server error"),
    )


def register_exception_handlers(app: FastAPI) -> None:
    app.add_exception_handler(DataQError, _dataq_error_handler)
    app.add_exception_handler(StarletteHTTPException, _http_exception_handler)
    app.add_exception_handler(RequestValidationError, _validation_exception_handler)
    app.add_exception_handler(Exception, _unhandled_exception_handler)
