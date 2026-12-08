"""Edge cases found in the 2026-12-08 hardening pass: each would otherwise lose data, accept
nonsense or turn a bad request into a 500."""

from datetime import date
from decimal import Decimal

import pytest
from fastapi import Depends, FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

from app.api.errors import register_error_handlers
from app.core.middleware import RequestIDMiddleware
from app.domain.models import (
    MAX_TENURE_MONTHS,
    LoanApplicationCreate,
    LoanApplicationPatch,
    reject_control_chars,
)
from app.extractors.common import parse_amount, parse_date
from app.services.application_service import _parse_list_cursor
from app.services.review_package import _parse_txn_cursor
from app.services.submission_service import clean_upload_filename

NUL = chr(0)
_BASE = {
    "policy_profile_key": "p",
    "business_name": "b",
    "applicant_name": "a",
    "requested_amount": "100000.00",
    "requested_tenure_months": 12,
    "declared_monthly_revenue": "0",
}


# --- amounts --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("₹ 1,234/-", "1234"),  # Indian "/-" suffix
        ("Rs.500/-", "500"),
        ("+1,234.00", "1234.00"),
        ("-₹ 1,234.00", "-1234.00"),
        ("INR -1,234.00", "-1234.00"),
        ("1,23,456.78", "123456.78"),
    ],
)
def test_amount_formats_parse(text, expected):
    assert parse_amount(text) == Decimal(expected)


@pytest.mark.parametrize(
    "text",
    [
        "99999999999999999999.00",  # > NUMERIC(18,2): would abort the whole insert
        "1234.5678",  # > 2 decimals: the DB would silently round it
    ],
)
def test_amounts_the_database_cannot_hold_are_rejected(text):
    assert parse_amount(text) is None


def test_largest_storable_amount_still_parses():
    assert parse_amount("9999999999999999.99") == Decimal("9999999999999999.99")


# --- dates ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("05 Sept 2024", date(2024, 9, 5)),
        ("05-Sept-2024", date(2024, 9, 5)),
        ("05/01/24 10:30", date(2024, 1, 5)),
        ("05/01/2024 10:30:15 PM", date(2024, 1, 5)),
        ("29/02/2024", date(2024, 2, 29)),
    ],
)
def test_date_formats_parse(text, expected):
    assert parse_date(text) == expected


@pytest.mark.parametrize("text", ["01/01/0001", "01/01/9999", "31/02/2024", "29/02/2023"])
def test_implausible_or_impossible_dates_are_rejected(text):
    assert parse_date(text) is None


# --- request validation ---------------------------------------------------------------------


def test_tenure_upper_bound():
    LoanApplicationCreate(**{**_BASE, "requested_tenure_months": MAX_TENURE_MONTHS})
    with pytest.raises(ValidationError):
        LoanApplicationCreate(**{**_BASE, "requested_tenure_months": 2**31})
    with pytest.raises(ValidationError):
        LoanApplicationPatch(requested_tenure_months=MAX_TENURE_MONTHS + 1)


def test_nul_in_text_is_rejected_but_newlines_are_fine():
    with pytest.raises(ValidationError):
        LoanApplicationCreate(**{**_BASE, "business_name": "Acme" + NUL})
    ok = LoanApplicationCreate(**{**_BASE, "loan_purpose": "line one\nline two\ttabbed"})
    assert ok.loan_purpose == "line one\nline two\ttabbed"


def test_reject_control_chars_walks_nested_values():
    with pytest.raises(ValueError):
        reject_control_chars({"a": ["ok", {"b": "x" + chr(7)}]})
    assert reject_control_chars({"a": ["ok", 1, None]}) == {"a": ["ok", 1, None]}


def test_negative_zero_is_normalised():
    created = LoanApplicationCreate(**{**_BASE, "declared_monthly_revenue": "-0.00"})
    assert str(created.declared_monthly_revenue) == "0.00"
    patched = LoanApplicationPatch(declared_existing_emi_total="-0")
    assert str(patched.declared_existing_emi_total) == "0"


def test_decision_comments_reject_nul():
    from app.api.routers.reviews import DecisionSubmitRequest

    with pytest.raises(ValidationError):
        DecisionSubmitRequest(
            decision="APPROVE",
            comments="fine" + NUL,
            analysis_run_id="00000000-0000-0000-0000-000000000001",
        )


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        (r"C:\fakepath\stmt.pdf", "stmt.pdf"),
        ("../../etc/passwd", "passwd"),
        ("bad" + NUL + "name.pdf", "badname.pdf"),
        ("   ", None),
        (None, None),
        ("नमस्ते.pdf", "नमस्ते.pdf"),
    ],
)
def test_upload_filename_cleaning(name, expected):
    assert clean_upload_filename(name) == expected


def test_upload_filename_is_cut_to_column_width():
    assert len(clean_upload_filename("a" * 400 + ".pdf")) == 300


# --- cursors --------------------------------------------------------------------------------


def test_cursors_out_of_integer_range_are_rejected():
    from app.core.errors import ValidationFailedError

    with pytest.raises(ValidationFailedError):
        _parse_txn_cursor("2024-01-01|99999999999999999999")
    with pytest.raises(ValidationFailedError):
        _parse_txn_cursor("2024-01-01|-1")
    with pytest.raises(ValidationFailedError):
        _parse_list_cursor(
            "99999999999|2024-01-01T00:00:00|00000000-0000-0000-0000-000000000001",
            is_in_review=True,
        )
    assert _parse_txn_cursor("2024-01-01|7") == (date(2024, 1, 1), 7)


# --- HTTP layer -----------------------------------------------------------------------------


def _app() -> FastAPI:
    from app.main import reject_control_chars_in_query

    app = FastAPI(dependencies=[Depends(reject_control_chars_in_query)])
    app.add_middleware(RequestIDMiddleware)
    register_error_handlers(app)

    @app.get("/echo")
    async def echo(q: str | None = None):
        return {"q": q}

    return app


async def _get(path: str, headers: dict[str, str] | None = None):
    async with AsyncClient(transport=ASGITransport(app=_app()), base_url="http://t") as ac:
        return await ac.get(path, headers=headers or {})


async def test_query_with_nul_is_a_422_not_a_500():
    resp = await _get("/echo?q=abc%00def")
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "ERR_VALIDATION"
    assert (await _get("/echo?q=normal%20text")).status_code == 200


async def test_unsafe_request_id_is_replaced():
    long_id = "x" * 500
    resp = await _get("/echo", headers={"X-Request-ID": long_id})
    assert resp.headers["X-Request-ID"] != long_id
    assert len(resp.headers["X-Request-ID"]) == 36  # a fresh UUID
    ok = await _get("/echo", headers={"X-Request-ID": "trace-abc.123"})
    assert ok.headers["X-Request-ID"] == "trace-abc.123"


# --- statement header merged by a vision transcription (seen on Bedrock, 2026-12-08) --------


def test_period_end_is_read_when_header_fields_run_together():
    from app.extractors.bank_statement import parse_header

    merged = (
        "Northwind Co-operative Bank — STATEMENT OF ACCOUNT Account Holder: Niman Packaging | "
        "Statement Period: 01/10/2024 to 30/09/2026 Opening Balance: 3,44,000.00 | "
        "Closing Balance: 63,59,144.28"
    )
    meta = parse_header(merged)
    assert (meta["period_start"], meta["period_end"]) == ("2024-10-01", "2026-09-30")
    spaced = parse_header("Statement Period: 01 Oct 2024 to 30 Sep 2026")
    assert (spaced["period_start"], spaced["period_end"]) == ("2024-10-01", "2026-09-30")
