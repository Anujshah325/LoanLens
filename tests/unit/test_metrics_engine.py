"""Hand-computed table tests for the M08 financial engine, bank metrics (P1-09). Pure."""

import json
import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest

from app.domain.enums import TxnCategory, TxnDirection
from app.engine.emi import amortised_emi, detect_emis
from app.engine.inputs import (
    ClassifiedTxn,
    DeclaredFigures,
    MetricParams,
    MetricsInput,
    StatementSummary,
)
from app.engine.metrics import compute_metrics, full_months
from app.engine.patterns import detect_round_trips, end_of_day_balances

D = Decimal
C = TxnCategory
DOC = uuid.uuid4()
DECLARED = DeclaredFigures(D("120000"), 12, D("0.12"), D("100000"), D("5000"))


class Book:
    """Builds chronological transactions with running balances for one account."""

    def __init__(self, opening: str = "0", doc: uuid.UUID = DOC):
        self.balance = D(opening)
        self.opening = D(opening)
        self.doc = doc
        self.rows: list[ClassifiedTxn] = []

    def add(self, day: date, amount: str, category: C, party: str | None = None, tags=()):
        credit = (
            category
            in {
                C.OPERATING_REVENUE,
                C.OWNER_CAPITAL,
                C.LOAN_DISBURSAL,
                C.SELF_TRANSFER,
                C.RELATED_PARTY_CREDIT,
                C.CASH_DEPOSIT,
                C.REFUND_REVERSAL,
                C.INTEREST_INCOME,
                C.OTHER_CREDIT,
            }
            or "CR" in tags
        )
        self.balance += D(amount) if credit else -D(amount)
        t = ClassifiedTxn(
            id=uuid.uuid4(),
            document_id=self.doc,
            row_index=len(self.rows) + 1,
            page_number=1,
            txn_date=day,
            direction=TxnDirection.CREDIT if credit else TxnDirection.DEBIT,
            amount=D(amount),
            balance=self.balance,
            category=category,
            counterparty_key=party,
            rule_tags=tuple(x for x in tags if x != "CR"),
        )
        self.rows.append(t)
        return t

    def statement(self, start: date, end: date, account: str = "XXXX1111") -> StatementSummary:
        return StatementSummary(self.doc, account, start, end, self.opening, self.balance, 10, 0)


def run(book: Book, start: date, end: date, params=None, declared=DECLARED):
    metrics = compute_metrics(
        MetricsInput(declared, book.rows, [book.statement(start, end)], params or MetricParams())
    )
    return {m.key: m for m in metrics if m.period is None}, metrics


def months(n: int, start=date(2026, 1, 1)) -> list[date]:
    out, d = [], start
    for _ in range(n):
        out.append(d)
        d = (d.replace(day=28) + timedelta(days=4)).replace(day=1)
    return out


def month_end(d: date) -> date:
    return (d.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)


# --- amortisation --------------------------------------------------------------------------


def test_amortised_emi_matches_the_standard_formula():
    assert amortised_emi(D("100000"), D("0.12"), 12).quantize(D("0.01")) == D("8884.88")
    assert amortised_emi(D("120000"), D("0"), 12) == D("10000")  # r = 0 → P/n
    with pytest.raises(ValueError):
        amortised_emi(D("1"), D("0.1"), 0)


# --- window --------------------------------------------------------------------------------


def test_full_months_allow_three_day_edges_only():
    s = StatementSummary(DOC, "A", date(2026, 1, 4), date(2026, 3, 28), None, None)
    assert full_months([s], []) == ["2026-01", "2026-02", "2026-03"]
    s = StatementSummary(DOC, "A", date(2026, 1, 5), date(2026, 3, 27), None, None)
    assert full_months([s], []) == ["2026-02"]


def test_window_takes_the_last_n_full_months():
    book = Book("100")
    ms = months(14)
    for m in ms:
        book.add(m + timedelta(days=9), "1000", C.OPERATING_REVENUE, "BUYER")
    agg, _ = run(book, ms[0], month_end(ms[-1]))
    assert agg["window_months"].value == 12
    assert agg["window_months"].details["months"][0] == "2026-03"
    assert agg["window_months"].details["full_months_available"] == 14


def test_no_statements_gives_reasons_not_zeros():
    metrics = compute_metrics(MetricsInput(DECLARED, [], [], MetricParams()))
    agg = {m.key: m for m in metrics}
    assert agg["window_months"].value == 0
    assert agg["verified_monthly_revenue"].value is None
    assert agg["verified_monthly_revenue"].details["reason"] == "no_bank_statements"
    assert agg["foir_ratio"].value is None
    assert agg["existing_emi_total_used"].value == D("5000")  # declared still known
    assert agg["proposed_emi"].value.quantize(D("0.01")) == D("10661.85")


# --- revenue -------------------------------------------------------------------------------


def test_one_month_only():
    book = Book("0")
    book.add(date(2026, 2, 10), "30000", C.OPERATING_REVENUE, "A")
    book.add(date(2026, 2, 20), "10000", C.OPERATING_REVENUE, "B")
    agg, series = run(book, date(2026, 2, 1), date(2026, 2, 28))
    assert agg["window_months"].value == 1
    assert agg["verified_monthly_revenue"].value == D("40000")
    assert agg["revenue_volatility_ratio"].value == 0
    assert agg["revenue_trend_ratio"].value is None
    assert agg["revenue_trend_ratio"].details["reason"] == "needs_6_months"
    assert agg["top_customer_concentration_ratio"].value == D("0.75")
    assert [(m.period, m.value) for m in series if m.key == "monthly_operating_credits"] == [
        ("2026-02", D("40000"))
    ]


def test_revenue_ratios_hand_computed():
    book = Book("0")
    book.add(date(2026, 3, 2), "60000", C.OPERATING_REVENUE, "A")
    book.add(date(2026, 3, 3), "20000", C.OWNER_CAPITAL, "OWNER")
    book.add(date(2026, 3, 4), "10000", C.CASH_DEPOSIT)
    book.add(date(2026, 3, 5), "10000", C.UNCLASSIFIED, tags=("CR",))
    book.add(date(2026, 3, 6), "500", C.BOUNCE_RETURN, tags=("CR", "BOUNCE_PATTERN"))
    agg, series = run(book, date(2026, 3, 1), date(2026, 3, 31))
    total = [m.value for m in series if m.key == "monthly_total_credits"]
    assert total == [D("100000")]  # the bounce reversal credit is excluded
    assert agg["non_operating_credit_ratio"].value == D("0.2")
    assert agg["cash_deposit_ratio"].value == D("0.1")
    assert agg["unclassified_credit_ratio"].value == D("0.1")
    assert agg["verified_monthly_revenue"].value == D("60000")  # unclassified/cash not revenue
    with_cash, _ = run(
        book, date(2026, 3, 1), date(2026, 3, 31), MetricParams(count_cash_deposits_as_revenue=True)
    )
    assert with_cash["verified_monthly_revenue"].value == D("70000")


def test_all_credits_unclassified_means_zero_revenue_and_no_foir():
    book = Book("0")
    book.add(date(2026, 4, 10), "50000", C.UNCLASSIFIED, tags=("CR",))
    agg, _ = run(book, date(2026, 4, 1), date(2026, 4, 30))
    assert agg["verified_monthly_revenue"].value == 0
    assert agg["unclassified_credit_ratio"].value == 1
    assert agg["foir_ratio"].value is None and agg["foir_ratio"].details["reason"] == "zero_income"
    assert agg["revenue_volatility_ratio"].value is None
    assert agg["top_customer_concentration_ratio"].value is None


def test_volatility_median_and_trend_over_six_months():
    book = Book("0")
    values = ["100", "100", "100", "200", "200", "200"]
    ms = months(6)
    for m, v in zip(ms, values, strict=True):
        book.add(m + timedelta(days=4), v, C.OPERATING_REVENUE, "A")
    agg, _ = run(book, ms[0], month_end(ms[-1]))
    assert agg["verified_monthly_revenue"].value == D("150")
    assert agg["verified_monthly_revenue_median"].value == D("150")
    assert agg["revenue_volatility_ratio"].value.quantize(D("0.000001")) == D("0.333333")
    assert agg["revenue_trend_ratio"].value == D("1")  # (200 − 100) / 100


def test_empty_months_count_as_zero():
    book = Book("0")
    book.add(date(2026, 1, 10), "300", C.OPERATING_REVENUE, "A")
    agg, _ = run(book, date(2026, 1, 1), date(2026, 3, 31))
    assert agg["verified_monthly_revenue"].value == D("100")  # 300 over 3 months


# --- obligations ---------------------------------------------------------------------------


def _emi_book(amounts_and_days: list[tuple[str, date]], party="LENDER-EMI"):
    book = Book("1000000")
    for amount, day in amounts_and_days:
        book.add(day, amount, C.EMI_REPAYMENT, party, tags=("NACH_ECS",))
    return book


def test_emi_series_detected_and_used_for_foir():
    book = _emi_book([("24000", date(2026, m, 5)) for m in range(1, 7)])
    book.add(date(2026, 3, 10), "200000", C.OPERATING_REVENUE, "BUYER")
    agg, _ = run(book, date(2026, 1, 1), date(2026, 6, 30))
    assert agg["detected_emi_total"].value == D("24000")
    assert agg["detected_emi_count"].value == 1
    assert agg["existing_emi_total_used"].value == D("24000")  # > declared 5000
    assert agg["existing_emi_total_used"].details["basis"] == "detected"
    proposed = amortised_emi(D("120000"), D("0.12"), 12)
    revenue = D("200000") / 6
    assert agg["foir_ratio"].value == (D("24000") + proposed) / revenue
    assert len(agg["detected_emi_total"].details["series"][0]["transaction_ids"]) == 6


def test_missed_month_breaks_the_series():
    days = [
        date(2026, 1, 5),
        date(2026, 2, 5),
        date(2026, 3, 5),
        date(2026, 5, 5),
        date(2026, 6, 5),
    ]
    book = _emi_book([("24000", d) for d in days])
    emis = detect_emis(
        book.rows, MetricParams(), window_start=date(2026, 1, 1), window_end=date(2026, 6, 30)
    )
    assert [(e.occurrences, e.active) for e in emis] == [(3, False)]  # Jan–Mar, ended in March


@pytest.mark.parametrize(("third", "detected"), [("24480", True), ("24481", False)])
def test_amount_drift_at_the_tolerance_edge(third, detected):
    book = _emi_book(
        [("24000", date(2026, 1, 5)), ("24000", date(2026, 2, 5)), (third, date(2026, 3, 5))]
    )
    emis = detect_emis(
        book.rows, MetricParams(), window_start=date(2026, 1, 1), window_end=date(2026, 3, 31)
    )
    assert bool(emis) is detected


def test_bounce_charges_never_form_an_emi_series():
    book = Book("100000")
    for m in range(1, 5):
        book.add(
            date(2026, m, 6),
            "590",
            C.BOUNCE_RETURN,
            "RETURN CHARGES + GST",
            tags=("BOUNCE_PATTERN", "BOUNCE_CHARGE", "NACH_ECS"),
        )
    emis = detect_emis(
        book.rows, MetricParams(), window_start=date(2026, 1, 1), window_end=date(2026, 4, 30)
    )
    assert emis == []


# --- banking behaviour ---------------------------------------------------------------------


def test_average_daily_balance_and_negative_days_hand_computed():
    book = Book("1000")
    book.add(date(2026, 2, 11), "1000", C.OPERATING_REVENUE, "A")  # 2000 from Feb 11
    book.add(date(2026, 2, 21), "2500", C.SUPPLIER_PAYMENT, "S")  # −500 from Feb 21
    agg, _ = run(book, date(2026, 2, 1), date(2026, 2, 28))
    # 10 days × 1000 + 10 days × 2000 + 8 days × −500 = 26000 over 28 days
    assert agg["average_daily_balance"].value == D("26000") / D("28")
    assert agg["minimum_balance"].value == D("-500")
    assert agg["negative_balance_days"].value == 8


def test_bounce_count_excludes_charges():
    book = Book("50000")
    book.add(date(2026, 1, 9), "24000", C.BOUNCE_RETURN, tags=("BOUNCE_PATTERN",))
    book.add(date(2026, 1, 9), "590", C.BOUNCE_RETURN, tags=("BOUNCE_PATTERN", "BOUNCE_CHARGE"))
    agg, _ = run(book, date(2026, 1, 1), date(2026, 1, 31))
    assert agg["bounce_count"].value == 1 and agg["bounce_charge_count"].value == 1


@pytest.mark.parametrize(
    ("days", "debit_amount", "counted"),
    [(3, "105000", True), (4, "100000", False), (3, "105001", False), (0, "95000", True)],
)
def test_round_trip_at_the_day_and_tolerance_edges(days, debit_amount, counted):
    book = Book("0")
    c = book.add(date(2026, 1, 10), "100000", C.RELATED_PARTY_CREDIT, "VINDHYA TRADING")
    book.add(
        date(2026, 1, 10) + timedelta(days=days),
        debit_amount,
        C.RELATED_PARTY_DEBIT,
        "VINDHYA TRADING",
    )
    pairs = detect_round_trips(book.rows, MetricParams())
    assert bool(pairs) is counted
    if counted:
        assert pairs[0].credit_id == c.id


def test_round_trips_need_the_minimum_amount_and_count_self_transfers():
    book = Book("0")
    book.add(date(2026, 1, 10), "40000", C.RELATED_PARTY_CREDIT, "X")
    book.add(date(2026, 1, 11), "40000", C.RELATED_PARTY_DEBIT, "X")  # below ₹50,000
    book.add(date(2026, 1, 15), "80000", C.SELF_TRANSFER, "OWN AC 1")
    book.add(date(2026, 1, 16), "80000", C.SELF_TRANSFER_OUT, "OWN AC 2")
    agg, _ = run(book, date(2026, 1, 1), date(2026, 1, 31))
    assert agg["round_trip_count"].value == 1 and agg["round_trip_amount"].value == D("80000")


def test_two_accounts_balances_are_combined():
    a, b = Book("1000", uuid.uuid4()), Book("500", uuid.uuid4())
    a.add(date(2026, 1, 16), "1000", C.OPERATING_REVENUE, "A")
    metrics = compute_metrics(
        MetricsInput(
            DECLARED,
            a.rows + b.rows,
            [
                a.statement(date(2026, 1, 1), date(2026, 1, 31), "XXXX1"),
                b.statement(date(2026, 1, 1), date(2026, 1, 31), "XXXX2"),
            ],
        )
    )
    adb = next(m for m in metrics if m.key == "average_daily_balance")
    # A: 15 days × 1000 + 16 days × 2000; B: 31 days × 500
    assert adb.value == (D(15 * 1000 + 16 * 2000) + D(31 * 500)) / D(31)


def test_unsorted_transactions_are_rejected():
    book = Book("0")
    book.add(date(2026, 1, 10), "100", C.OPERATING_REVENUE)
    book.add(date(2026, 1, 5), "100", C.OPERATING_REVENUE)
    with pytest.raises(ValueError):
        end_of_day_balances(book.rows, D("0"), date(2026, 1, 1), date(2026, 1, 31))


def test_every_detail_is_json_safe():
    book = _emi_book([("24000", date(2026, m, 5)) for m in range(1, 4)])
    book.add(date(2026, 2, 10), "100000", C.OPERATING_REVENUE, "BUYER")
    _, metrics = run(book, date(2026, 1, 1), date(2026, 3, 31))
    for m in metrics:
        json.dumps(m.details)  # no Decimal/date/UUID left
