"""
app/engine/inputs.py
--------------------
Pure input/output types for the financial engine (M08 §3). Plain frozen dataclasses: the
services layer builds them from the database; the engine never does I/O.
"""

import uuid
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

from app.domain.enums import MetricUnit, TxnCategory, TxnDirection


@dataclass(frozen=True)
class ClassifiedTxn:
    """A bank row with its category for the current analysis run."""

    id: uuid.UUID
    document_id: uuid.UUID
    row_index: int
    page_number: int
    txn_date: date
    direction: TxnDirection
    amount: Decimal
    balance: Decimal | None
    category: TxnCategory
    counterparty_key: str | None = None
    rule_tags: tuple[str, ...] = ()

    @property
    def is_credit(self) -> bool:
        return self.direction == TxnDirection.CREDIT


@dataclass(frozen=True)
class StatementSummary:
    """One extracted bank statement document (from documents.extraction_summary)."""

    document_id: uuid.UUID
    account: str | None  # masked account number; None → treated as its own account
    period_start: date | None
    period_end: date | None
    opening_balance: Decimal | None
    closing_balance: Decimal | None
    rows_balance_ok: int = 0
    rows_balance_failed: int = 0


@dataclass(frozen=True)
class DeclaredFigures:
    requested_amount: Decimal
    requested_tenure_months: int
    requested_interest_rate_annual: Decimal | None
    declared_monthly_revenue: Decimal
    declared_existing_emi_total: Decimal


@dataclass(frozen=True)
class MetricParams:
    """From the policy profile `metrics` section plus `default_interest_rate_annual` (M11)."""

    analysis_window_months: int = 12
    min_months_required: int = 6
    count_cash_deposits_as_revenue: bool = False
    income_margin_ratio: Decimal = Decimal("1.00")
    emi_min_occurrences: int = 3
    emi_amount_tolerance_pct: Decimal = Decimal("2")
    round_trip_days: int = 3
    round_trip_tolerance_pct: Decimal = Decimal("5")
    round_trip_min_amount: Decimal = Decimal("50000.00")
    default_interest_rate_annual: Decimal = Decimal("0.18")


@dataclass(frozen=True)
class MetricsInput:
    declared: DeclaredFigures
    transactions: list[ClassifiedTxn]
    statements: list[StatementSummary]
    params: MetricParams = field(default_factory=MetricParams)


@dataclass(frozen=True)
class Metric:
    """`value=None` means "could not be computed"; `details["reason"]` says why (never 0 as a
    stand-in). Values are unrounded; persistence quantises (INR 2 dp, RATIO 6 dp)."""

    key: str
    value: Decimal | None
    unit: MetricUnit
    period: str | None = None
    details: dict[str, Any] = field(default_factory=dict)
