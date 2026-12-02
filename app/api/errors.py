"""
app/api/errors.py
-----------------
HTTP exception handlers for LoanLens (M01).
Formats all error responses into the standard error envelope:
  {"error": {"code": "...", "message": "...", "request_id": "...", "details": {...}}}
"""

import logging
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from slowapi.errors import RateLimitExceeded
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.errors import LoanLensError
from app.core.middleware import get_request_id

logger = logging.getLogger(__name__)

_HTTP_STATUS_CODE_MAP: dict[int, str] = {
    401: "ERR_UNAUTHENTICATED",
    403: "ERR_FORBIDDEN",
    404: "ERR_NOT_FOUND",
    409: "ERR_INVALID_STATE",
    422: "ERR_VALIDATION",
    429: "ERR_RATE_LIMITED",
    502: "ERR_STORAGE",
}


def _resolve_request_id(request: Request) -> str:
    """Resolve request_id even if ServerErrorMiddleware caught an error outside middleware."""
    rid = get_request_id()
    if rid != "no-request-id":
        return rid
    return getattr(request.state, "request_id", None) or request.headers.get("X-Request-ID") or rid


def _build_error_response(
    *,
    request: Request,
    status_code: int,
    code: str,
    message: str,
    details: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    """Build a JSONResponse matching the LoanLens API_SPEC §3 error envelope."""
    return JSONResponse(
        status_code=status_code,
        content={
            "error": {
                "code": code,
                "message": message,
                "request_id": _resolve_request_id(request),
                "details": details if details is not None else {},
            }
        },
        headers=headers,
    )


async def loanlens_error_handler(request: Request, exc: LoanLensError) -> JSONResponse:
    """Handle domain LoanLensError exceptions."""
    return _build_error_response(
        request=request,
        status_code=exc.http_status,
        code=exc.code,
        message=exc.message,
        details=exc.details,
    )


async def validation_error_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    """Handle FastAPI/Pydantic request validation errors."""
    fields = [
        {
            "loc": [str(part) for part in err.get("loc", ())],
            "msg": err.get("msg", "Invalid value"),
            "type": err.get("type", "value_error"),
        }
        for err in exc.errors()
    ]
    return _build_error_response(
        request=request,
        status_code=422,
        code="ERR_VALIDATION",
        message="Request validation failed.",
        details={"fields": fields},
    )


async def rate_limit_error_handler(
    request: Request, exc: RateLimitExceeded
) -> JSONResponse:
    """Handle slowapi RateLimitExceeded with ERR_RATE_LIMITED envelope."""
    return _build_error_response(
        request=request,
        status_code=429,
        code="ERR_RATE_LIMITED",
        message=f"Rate limit exceeded: {exc.detail}",
        details={"limit": str(exc.detail)},
    )


async def http_exception_handler(
    request: Request, exc: StarletteHTTPException
) -> JSONResponse:
    """Wrap standard HTTPException responses into the standard error envelope."""
    code = _HTTP_STATUS_CODE_MAP.get(exc.status_code, "ERR_INTERNAL")
    if exc.status_code == 403 and isinstance(exc.detail, str) and "API Key" in exc.detail:
        code = "ERR_INVALID_API_KEY"
    message = exc.detail if isinstance(exc.detail, str) else "HTTP error"
    return _build_error_response(
        request=request,
        status_code=exc.status_code,
        code=code,
        message=message,
        headers=dict(exc.headers) if exc.headers else None,
    )


async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """Catch-all handler that logs the exception and hides internal details."""
    rid = _resolve_request_id(request)
    logger.exception(
        "Unhandled exception processing %s %s",
        request.method,
        request.url.path,
        extra={"request_id": rid},
    )
    return _build_error_response(
        request=request,
        status_code=500,
        code="ERR_INTERNAL",
        message="Internal server error.",
        details={},
    )


def register_error_handlers(app: FastAPI) -> None:
    """Register all LoanLens exception handlers on the FastAPI application."""
    app.add_exception_handler(LoanLensError, loanlens_error_handler)
    app.add_exception_handler(RequestValidationError, validation_error_handler)
    app.add_exception_handler(RateLimitExceeded, rate_limit_error_handler)
    app.add_exception_handler(StarletteHTTPException, http_exception_handler)
    app.add_exception_handler(Exception, unhandled_exception_handler)
