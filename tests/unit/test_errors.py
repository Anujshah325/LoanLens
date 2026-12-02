"""Unit tests for LoanLensError hierarchy and HTTP error envelope handlers (M01)."""

import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel
from slowapi.errors import RateLimitExceeded

from app.api.errors import register_error_handlers
from app.core.errors import (
    ApplicationImmutableError,
    CommentsRequiredError,
    DuplicateExternalRefError,
    ForbiddenError,
    InvalidApiKeyError,
    InvalidStateError,
    LoanLensError,
    NoFilesError,
    NotFoundError,
    PolicyProfileNotFoundError,
    RateLimitedError,
    StaleAnalysisError,
    StorageError,
    TicketOutOfRangeError,
    TooManyFilesError,
    UnauthenticatedError,
    UnsupportedFileTypeError,
    UploadNotFoundError,
    ValidationFailedError,
)
from app.core.middleware import RequestIDMiddleware


class _Body(BaseModel):
    count: int


def _make_test_app() -> FastAPI:
    test_app = FastAPI()
    test_app.add_middleware(RequestIDMiddleware)
    register_error_handlers(test_app)

    @test_app.get("/domain-error/{kind}")
    async def trigger_domain_error(kind: str):
        mapping: dict[str, LoanLensError] = {
            "unauth": UnauthenticatedError("Missing key"),
            "invalid_key": InvalidApiKeyError("Bad key"),
            "forbidden": ForbiddenError("Role denied"),
            "not_found": NotFoundError("Missing app", details={"id": "123"}),
            "validation": ValidationFailedError("Bad input"),
            "profile": PolicyProfileNotFoundError("Unknown profile"),
            "ticket": TicketOutOfRangeError("Amount too high"),
            "comments": CommentsRequiredError("Comments required"),
            "dup_ref": DuplicateExternalRefError("Already exists"),
            "state": InvalidStateError("Bad transition", details={"current": "REJECTED"}),
            "immutable": ApplicationImmutableError("Already decided"),
            "stale": StaleAnalysisError("Stale run"),
            "upload": UploadNotFoundError("Missing object"),
            "no_files": NoFilesError("No files"),
            "bad_type": UnsupportedFileTypeError("Not PDF"),
            "too_many": TooManyFilesError("Limit exceeded"),
            "rate": RateLimitedError("Slow down"),
            "storage": StorageError("S3 down"),
        }
        raise mapping[kind]

    @test_app.post("/validate")
    async def validate_body(body: _Body):
        return {"count": body.count}

    @test_app.get("/rate-limit")
    async def trigger_rate_limit():
        from limits import parse as parse_limit
        from slowapi.wrappers import Limit

        limit = Limit(
            limit=parse_limit("5 per 1 minute"),
            key_func=lambda req: "127.0.0.1",
            scope=None,
            per_method=False,
            methods=None,
            error_message=None,
            exempt_when=None,
            cost=1,
            override_defaults=False,
        )
        raise RateLimitExceeded(limit)

    @test_app.get("/http-403")
    async def trigger_http_403():
        raise HTTPException(status_code=403, detail="Invalid API Key")

    @test_app.get("/crash")
    async def trigger_crash():
        raise RuntimeError("secret-internal-trace")

    return test_app


@pytest.mark.parametrize(
    ("kind", "expected_status", "expected_code"),
    [
        ("unauth", 401, "ERR_UNAUTHENTICATED"),
        ("invalid_key", 403, "ERR_INVALID_API_KEY"),
        ("forbidden", 403, "ERR_FORBIDDEN"),
        ("not_found", 404, "ERR_NOT_FOUND"),
        ("validation", 422, "ERR_VALIDATION"),
        ("profile", 422, "ERR_POLICY_PROFILE_NOT_FOUND"),
        ("ticket", 422, "ERR_TICKET_OUT_OF_RANGE"),
        ("comments", 422, "ERR_COMMENTS_REQUIRED"),
        ("dup_ref", 409, "ERR_DUPLICATE_EXTERNAL_REF"),
        ("state", 409, "ERR_INVALID_STATE"),
        ("immutable", 409, "ERR_APPLICATION_IMMUTABLE"),
        ("stale", 409, "ERR_STALE_ANALYSIS"),
        ("upload", 409, "ERR_UPLOAD_NOT_FOUND"),
        ("no_files", 422, "ERR_NO_FILES"),
        ("bad_type", 422, "ERR_UNSUPPORTED_FILE_TYPE"),
        ("too_many", 422, "ERR_TOO_MANY_FILES"),
        ("rate", 429, "ERR_RATE_LIMITED"),
        ("storage", 502, "ERR_STORAGE"),
    ],
)
@pytest.mark.asyncio
async def test_domain_errors_return_standard_envelope(
    kind: str, expected_status: int, expected_code: str
):
    test_app = _make_test_app()
    async with AsyncClient(
        transport=ASGITransport(app=test_app), base_url="http://test"
    ) as ac:
        resp = await ac.get(f"/domain-error/{kind}", headers={"X-Request-ID": "req-abc"})

    assert resp.status_code == expected_status
    body = resp.json()
    assert body["error"]["code"] == expected_code
    assert body["error"]["request_id"] == "req-abc"
    assert isinstance(body["error"]["details"], dict)


@pytest.mark.asyncio
async def test_validation_error_returns_field_details():
    test_app = _make_test_app()
    async with AsyncClient(
        transport=ASGITransport(app=test_app), base_url="http://test"
    ) as ac:
        resp = await ac.post("/validate", json={"count": "not-an-int"})

    assert resp.status_code == 422
    err = resp.json()["error"]
    assert err["code"] == "ERR_VALIDATION"
    assert len(err["details"]["fields"]) == 1
    assert err["details"]["fields"][0]["loc"] == ["body", "count"]


@pytest.mark.asyncio
async def test_rate_limit_exceeded_returns_err_rate_limited():
    test_app = _make_test_app()
    async with AsyncClient(
        transport=ASGITransport(app=test_app), base_url="http://test"
    ) as ac:
        resp = await ac.get("/rate-limit")

    assert resp.status_code == 429
    err = resp.json()["error"]
    assert err["code"] == "ERR_RATE_LIMITED"
    assert "5 per 1 minute" in err["message"]


@pytest.mark.asyncio
async def test_http_exception_invalid_api_key_envelope():
    test_app = _make_test_app()
    async with AsyncClient(
        transport=ASGITransport(app=test_app), base_url="http://test"
    ) as ac:
        resp = await ac.get("/http-403")

    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "ERR_INVALID_API_KEY"


@pytest.mark.asyncio
async def test_unhandled_exception_hides_internal_details():
    test_app = _make_test_app()
    async with AsyncClient(
        transport=ASGITransport(app=test_app, raise_app_exceptions=False),
        base_url="http://test",
    ) as ac:
        resp = await ac.get("/crash", headers={"X-Request-ID": "req-crash"})

    assert resp.status_code == 500
    err = resp.json()["error"]
    assert err["code"] == "ERR_INTERNAL"
    assert err["request_id"] == "req-crash"
    assert "secret-internal-trace" not in err["message"]
