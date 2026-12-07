"""
app/engine/metrics.py
---------------------
Financial engine, bank metrics (M08 §4.1–4.4). Every number LoanLens shows is computed here,
deterministically, with Decimal (R-09). Pure: no DB, no LLM, no I/O.

A metric that cannot be computed has value None and details["reason"]; never 0 as a stand-in.
Details record the inputs (months, transaction ids, numerator/denominator) for citations.
"""

import calendar
import uuid
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from statistics import median
from typing import Any

from app.domain.enums import MetricUnit, TxnCategory
from app.engine.emi import amortised_emi, detect_emis
from app.engine.inputs import ClassifiedTxn, Metric, MetricsInput, StatementSummary
from app.engine.patterns import combined_daily_balances, detect_round_trips

EDGE_GAP_DAYS = 3  # a month is "full" if coverage misses at most this many days at its edges

NON_OPERATING = frozenset(
    {
        TxnCategory.OWNER_CAPITAL,
        TxnCategory.LOAN_DISBURSAL,
        TxnCategory.SELF_TRANSFER,
        TxnCategory.RELATED_PARTY_CREDIT,
        TxnCategory.REFUND_REVERSAL,
        TxnCategory.INTEREST_INCOME,
        TxnCategory.OTHER_CREDIT,
    }
)
INR, RATIO, COUNT, MONTHS = MetricUnit.INR, MetricUnit.RATIO, MetricUnit.COUNT, MetricUnit.MONTHS
_ZERO = Decimal("0")


def _s(value: Any) -> Any:
    """JSON-safe detail value (Decimals and dates as strings, no floats)."""
    if isinstance(value, Decimal | date):
        return str(value)
    if isinstance(value, list | tuple):
        return [_s(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _s(v) for k, v in value.items()}
    return str(value) if isinstance(value, uuid.UUID) else value


def _none(key: str, unit: MetricUnit, reason: str, **details: Any) -> Metric:
    return Metric(key, None, unit, details={"reason": reason, **_s(details)})


def _ratio(key: str, num: Decimal, den: Decimal, reason: str, **details: Any) -> Metric:
    if den == 0:
        return _none(key, RATIO, reason, numerator=num, denominator=den, **details)
    return Metric(
        key, num / den, RATIO, details=_s({"numerator": num, "denominator": den, **details})
    )


# --- window (§4.1) -------------------------------------------------------------------------


def _coverage(
    statements: list[StatementSummary], txns: list[ClassifiedTxn]
) -> list[tuple[date, date]]:
    """Merged covered intervals (gaps of <= EDGE_GAP_DAYS joined). A statement without a
    printed period is covered from its first to its last transaction."""
    intervals: list[tuple[date, date]] = []
    for s in statements:
        dates = [t.txn_date for t in txns if t.document_id == s.document_id]
        start = s.period_start or (min(dates) if dates else None)
        end = s.period_end or (max(dates) if dates else None)
        if start and end and start <= end:
            intervals.append((start, end))
    merged: list[tuple[date, date]] = []
    for start, end in sorted(intervals):
        if merged and (start - merged[-1][1]).days <= EDGE_GAP_DAYS + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def full_months(statements: list[StatementSummary], txns: list[ClassifiedTxn]) -> list[str]:
    """`YYYY-MM` months whose first and last days are covered (±EDGE_GAP_DAYS at the edges)."""
    months: list[str] = []
    for start, end in _coverage(statements, txns):
        y, m = start.year, start.month
        while date(y, m, 1) <= end:
            first = date(y, m, 1)
            last = date(y, m, calendar.monthrange(y, m)[1])
            if start <= first + timedelta(days=EDGE_GAP_DAYS) and end >= last - timedelta(
                days=EDGE_GAP_DAYS
            ):
                months.append(f"{y:04d}-{m:02d}")
            y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return sorted(set(months))


def _month_bounds(month: str) -> tuple[date, date]:
    y, m = int(month[:4]), int(month[5:])
    return date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])


def monthly_series(
    txns: list[ClassifiedTxn], categories: frozenset[TxnCategory] | None, months: list[str]
) -> dict[str, Decimal]:
    """Σ credit amounts per window month (0 for months without any); `categories=None` means
    every credit except BOUNCE_RETURN (reversals of the business's own debits)."""
    series = {m: _ZERO for m in months}
    for t in txns:
        if not t.is_credit:
            continue
        month = f"{t.txn_date.year:04d}-{t.txn_date.month:02d}"
        if month not in series:
            continue
        if (categories is None and t.category != TxnCategory.BOUNCE_RETURN) or (
            categories is not None and t.category in categories
        ):
            series[month] += t.amount
    return series


def _mean(values: list[Decimal]) -> Decimal:
    return sum(values, _ZERO) / Decimal(len(values))


# --- main ----------------------------------------------------------------------------------


def compute_metrics(inp: MetricsInput) -> list[Metric]:
    """All Phase-1 bank metrics: monthly series (period set) + aggregates (period None)."""
    p = inp.params
    txns = inp.transactions
    available = full_months(inp.statements, txns)
    months = available[-p.analysis_window_months :]
    out: list[Metric] = []

    declared_emi = inp.declared.declared_existing_emi_total
    rate = (
        inp.declared.requested_interest_rate_annual
        if inp.declared.requested_interest_rate_annual is not None
        else p.default_interest_rate_annual
    )
    proposed = amortised_emi(
        inp.declared.requested_amount, rate, inp.declared.requested_tenure_months
    )
    out.append(Metric("declared_emi_total", declared_emi, INR))
    out.append(
        Metric(
            "proposed_emi",
            proposed,
            INR,
            details=_s(
                {
                    "principal": inp.declared.requested_amount,
                    "annual_rate": rate,
                    "rate_source": "application"
                    if inp.declared.requested_interest_rate_annual is not None
                    else "profile_default",
                    "tenure_months": inp.declared.requested_tenure_months,
                }
            ),
        )
    )
    ok = sum(s.rows_balance_ok for s in inp.statements)
    checked = ok + sum(s.rows_balance_failed for s in inp.statements)
    out.append(_ratio("balance_check_ok_ratio", Decimal(ok), Decimal(checked), "no_checkable_rows"))

    if not months:
        reason = "no_bank_statements" if not inp.statements else "no_full_months"
        out.append(
            Metric("window_months", Decimal(0), MONTHS, details={"reason": reason, "months": []})
        )
        for key, unit in _WINDOW_DEPENDENT:
            out.append(_none(key, unit, reason))
        out.append(
            Metric(
                "existing_emi_total_used",
                declared_emi,
                INR,
                details=_s({"declared": declared_emi, "detected": None}),
            )
        )
        out.append(_none("foir_ratio", RATIO, reason))
        out.append(_none("average_balance_to_emi_ratio", RATIO, reason))
        return out

    window_start, window_end = _month_bounds(months[0])[0], _month_bounds(months[-1])[1]
    in_window = [t for t in txns if window_start <= t.txn_date <= window_end]
    out.append(
        Metric(
            "window_months",
            Decimal(len(months)),
            MONTHS,
            details=_s(
                {
                    "months": months,
                    "window_start": window_start,
                    "window_end": window_end,
                    "full_months_available": len(available),
                    "min_months_required": p.min_months_required,
                }
            ),
        )
    )

    # --- credits and revenue (§4.2)
    total = monthly_series(in_window, None, months)
    operating = monthly_series(in_window, frozenset({TxnCategory.OPERATING_REVENUE}), months)
    non_op = monthly_series(in_window, NON_OPERATING, months)
    cash = monthly_series(in_window, frozenset({TxnCategory.CASH_DEPOSIT}), months)
    unclassified = monthly_series(in_window, frozenset({TxnCategory.UNCLASSIFIED}), months)
    for key, series in (
        ("monthly_total_credits", total),
        ("monthly_operating_credits", operating),
        ("monthly_non_operating_credits", non_op),
        ("monthly_cash_deposits", cash),
        ("monthly_unclassified_credits", unclassified),
    ):
        out.extend(Metric(key, v, INR, period=m) for m, v in series.items())

    revenue_series = [
        operating[m] + (cash[m] if p.count_cash_deposits_as_revenue else _ZERO) for m in months
    ]
    verified = _mean(revenue_series)
    revenue_details = {
        "months": months,
        "cash_deposits_counted": p.count_cash_deposits_as_revenue,
        "unclassified_counted": False,  # conservative (D-030)
    }
    out.append(Metric("verified_monthly_revenue", verified, INR, details=_s(revenue_details)))
    out.append(
        Metric(
            "verified_monthly_revenue_median",
            Decimal(median(revenue_series)),
            INR,
            details=_s(revenue_details),
        )
    )
    op_values = [operating[m] for m in months]
    op_mean = _mean(op_values)
    if op_mean == 0:
        out.append(_none("revenue_volatility_ratio", RATIO, "zero_revenue"))
    else:
        variance = sum(((v - op_mean) ** 2 for v in op_values), _ZERO) / Decimal(len(op_values))
        out.append(
            Metric(
                "revenue_volatility_ratio",
                variance.sqrt() / op_mean,
                RATIO,
                details=_s({"mean": op_mean, "months": months}),
            )
        )
    sum_total = sum(total.values(), _ZERO)
    out.append(
        _ratio("non_operating_credit_ratio", sum(non_op.values(), _ZERO), sum_total, "no_credits")
    )
    out.append(_ratio("cash_deposit_ratio", sum(cash.values(), _ZERO), sum_total, "no_credits"))
    out.append(
        _ratio(
            "unclassified_credit_ratio", sum(unclassified.values(), _ZERO), sum_total, "no_credits"
        )
    )
    if len(months) < 6:
        out.append(_none("revenue_trend_ratio", RATIO, "needs_6_months", months=len(months)))
    else:
        first3, last3 = _mean(op_values[:3]), _mean(op_values[-3:])
        out.append(
            _ratio(
                "revenue_trend_ratio",
                last3 - first3,
                first3,
                "zero_revenue_at_start",
                first_3_months_mean=first3,
                last_3_months_mean=last3,
            )
        )

    # --- obligations (§4.3)
    emis = detect_emis(txns, p, window_start=window_start, window_end=window_end)
    active = [e for e in emis if e.active]
    detected_total = sum((e.monthly_amount for e in active), _ZERO)
    emi_details = {
        "series": [
            {
                "counterparty_key": e.counterparty_key,
                "monthly_amount": e.monthly_amount,
                "occurrences": e.occurrences,
                "first_date": e.first_date,
                "last_date": e.last_date,
                "active": e.active,
                "transaction_ids": list(e.transaction_ids),
            }
            for e in emis
        ]
    }
    out.append(Metric("detected_emi_total", detected_total, INR, details=_s(emi_details)))
    out.append(Metric("detected_emi_count", Decimal(len(active)), COUNT))
    existing = max(declared_emi, detected_total)
    out.append(
        Metric(
            "existing_emi_total_used",
            existing,
            INR,
            details=_s(
                {
                    "declared": declared_emi,
                    "detected": detected_total,
                    "basis": "declared" if declared_emi >= detected_total else "detected",
                }
            ),
        )
    )
    income_basis = verified * p.income_margin_ratio
    out.append(
        _ratio(
            "foir_ratio",
            existing + proposed,
            income_basis,
            "zero_income",
            existing_emi=existing,
            proposed_emi=proposed,
            income_margin_ratio=p.income_margin_ratio,
        )
    )

    # --- banking behaviour (§4.4)
    bounces = [t for t in in_window if t.category == TxnCategory.BOUNCE_RETURN]
    returns = [
        t for t in bounces if "BOUNCE_PATTERN" in t.rule_tags and "BOUNCE_CHARGE" not in t.rule_tags
    ]
    charges = [t for t in in_window if "BOUNCE_CHARGE" in t.rule_tags]
    out.append(
        Metric(
            "bounce_count",
            Decimal(len(returns)),
            COUNT,
            details=_s({"transaction_ids": [t.id for t in returns]}),
        )
    )
    out.append(
        Metric(
            "bounce_charge_count",
            Decimal(len(charges)),
            COUNT,
            details=_s({"transaction_ids": [t.id for t in charges]}),
        )
    )

    balances = combined_daily_balances(txns, inp.statements, window_start, window_end)
    if balances is None:
        for key, unit in (
            ("average_daily_balance", INR),
            ("minimum_balance", INR),
            ("negative_balance_days", MetricUnit.DAYS),
        ):
            out.append(_none(key, unit, "no_balances"))
        out.append(_none("average_balance_to_emi_ratio", RATIO, "no_balances"))
    else:
        values = list(balances.values())
        adb = _mean(values)
        out.append(Metric("average_daily_balance", adb, INR, details=_s({"days": len(values)})))
        low_day = min(balances, key=lambda d: balances[d])
        out.append(Metric("minimum_balance", balances[low_day], INR, details=_s({"date": low_day})))
        negative = [d for d, v in balances.items() if v < 0]
        out.append(
            Metric(
                "negative_balance_days",
                Decimal(len(negative)),
                MetricUnit.DAYS,
                details=_s({"first_dates": negative[:10]}),
            )
        )
        out.append(
            _ratio("average_balance_to_emi_ratio", adb, existing + proposed, "no_obligations")
        )

    pairs = detect_round_trips(in_window, p)
    out.append(
        Metric(
            "round_trip_count",
            Decimal(len(pairs)),
            COUNT,
            details=_s({"pairs": [[x.credit_id, x.debit_id] for x in pairs]}),
        )
    )
    out.append(
        Metric(
            "round_trip_amount",
            sum((x.credit_amount for x in pairs), _ZERO),
            INR,
            details=_s({"pairs": [[x.credit_id, x.debit_id] for x in pairs]}),
        )
    )

    by_party: dict[str, Decimal] = defaultdict(lambda: _ZERO)
    for t in in_window:
        if t.is_credit and t.category == TxnCategory.OPERATING_REVENUE:
            by_party[t.counterparty_key or "(unknown)"] += t.amount
    op_total = sum(by_party.values(), _ZERO)
    if op_total == 0:
        out.append(_none("top_customer_concentration_ratio", RATIO, "zero_revenue"))
    else:
        top = max(by_party, key=lambda k: by_party[k])
        out.append(
            _ratio(
                "top_customer_concentration_ratio",
                by_party[top],
                op_total,
                "zero_revenue",
                counterparty_key=top,
            )
        )
    return out


# Aggregates that need a window; reported as None (with the reason) when there is none.
_WINDOW_DEPENDENT: tuple[tuple[str, MetricUnit], ...] = (
    ("verified_monthly_revenue", INR),
    ("verified_monthly_revenue_median", INR),
    ("revenue_volatility_ratio", RATIO),
    ("non_operating_credit_ratio", RATIO),
    ("cash_deposit_ratio", RATIO),
    ("unclassified_credit_ratio", RATIO),
    ("revenue_trend_ratio", RATIO),
    ("detected_emi_total", INR),
    ("detected_emi_count", COUNT),
    ("bounce_count", COUNT),
    ("bounce_charge_count", COUNT),
    ("average_daily_balance", INR),
    ("minimum_balance", INR),
    ("negative_balance_days", MetricUnit.DAYS),
    ("round_trip_count", COUNT),
    ("round_trip_amount", INR),
    ("top_customer_concentration_ratio", RATIO),
)
