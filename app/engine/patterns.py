"""
app/engine/patterns.py
----------------------
Balance series and round-trip detection (M08 §4.4). Pure, Decimal only.
"""

import uuid
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from app.domain.enums import TxnCategory
from app.engine.inputs import ClassifiedTxn, MetricParams, StatementSummary


def end_of_day_balances(
    txns: list[ClassifiedTxn], opening: Decimal | None, start: date, end: date
) -> dict[date, Decimal] | None:
    """End-of-day balance for every day in [start, end] for ONE account: the balance after the
    day's last transaction, carried forward over days without transactions, starting from the
    opening balance. Transactions must be in chronological order (the extractor's job).
    None if the account's balances are not known."""
    rows = [t for t in txns if t.balance is not None]
    if not rows and opening is None:
        return None
    for a, b in zip(txns, txns[1:], strict=False):
        if (b.txn_date, b.row_index) < (a.txn_date, a.row_index) and a.document_id == b.document_id:
            raise ValueError("transactions must be sorted chronologically")
    last_of_day: dict[date, Decimal] = {}
    for t in rows:
        last_of_day[t.txn_date] = t.balance  # later rows of the same day overwrite earlier
    # Balance at the start: the opening balance, or the last known balance before `start`.
    current = opening
    for t in rows:
        if t.txn_date < start:
            current = t.balance
    if current is None:  # no opening and no earlier row: start from the first known balance
        current = rows[0].balance
    out: dict[date, Decimal] = {}
    day = start
    while day <= end:
        current = last_of_day.get(day, current)
        out[day] = current  # type: ignore[assignment]
        day += timedelta(days=1)
    return out


def combined_daily_balances(
    txns: list[ClassifiedTxn], statements: list[StatementSummary], start: date, end: date
) -> dict[date, Decimal] | None:
    """Sum of every account's end-of-day balance (several statements of one account are
    treated as one account, opening from the earliest)."""
    by_doc = {s.document_id: s for s in statements}
    accounts: dict[str, list[StatementSummary]] = {}
    for s in statements:
        accounts.setdefault(s.account or f"doc:{s.document_id}", []).append(s)
    total: dict[date, Decimal] | None = None
    for stmts in accounts.values():
        docs = {s.document_id for s in stmts}
        rows = sorted(
            (t for t in txns if t.document_id in docs),
            key=lambda t: (t.txn_date, by_doc[t.document_id].period_start or date.min, t.row_index),
        )
        earliest = min(stmts, key=lambda s: s.period_start or date.max)
        series = end_of_day_balances(_resequence(rows), earliest.opening_balance, start, end)
        if series is None:
            continue
        total = series if total is None else {d: total[d] + series[d] for d in total}
    return total


def _resequence(rows: list[ClassifiedTxn]) -> list[ClassifiedTxn]:
    """Rows of one account from several statements, in merged chronological order. Row
    indexes restart per document, so they are replaced by the merged position."""
    from dataclasses import replace

    return [replace(t, row_index=i) for i, t in enumerate(rows, start=1)]


@dataclass(frozen=True)
class RoundTripPair:
    credit_id: uuid.UUID
    debit_id: uuid.UUID
    counterparty_key: str | None
    credit_amount: Decimal
    debit_amount: Decimal
    days_apart: int
    kind: str  # "same_counterparty" | "self_transfer"


def detect_round_trips(txns: list[ClassifiedTxn], params: MetricParams) -> list[RoundTripPair]:
    """Money in then out again: a credit from X followed within `round_trip_days` by a debit to
    X of a similar amount (±tolerance of the credit), both >= the minimum amount; also a
    self-transfer in followed by a self-transfer out. Each transaction is used once."""
    tolerance = params.round_trip_tolerance_pct / Decimal(100)
    big = [t for t in txns if t.amount >= params.round_trip_min_amount]
    credits = sorted((t for t in big if t.is_credit), key=lambda t: (t.txn_date, t.row_index))
    debits = sorted((t for t in big if not t.is_credit), key=lambda t: (t.txn_date, t.row_index))
    used: set[uuid.UUID] = set()
    pairs: list[RoundTripPair] = []
    for c in credits:
        self_in = c.category == TxnCategory.SELF_TRANSFER
        for d in debits:
            if d.id in used:
                continue
            days = (d.txn_date - c.txn_date).days
            if days < 0:
                continue
            if days > params.round_trip_days:
                break
            same_party = bool(c.counterparty_key) and c.counterparty_key == d.counterparty_key
            self_pair = self_in and d.category == TxnCategory.SELF_TRANSFER_OUT
            if (same_party or self_pair) and abs(d.amount - c.amount) <= c.amount * tolerance:
                used.add(d.id)
                pairs.append(
                    RoundTripPair(
                        c.id,
                        d.id,
                        c.counterparty_key,
                        c.amount,
                        d.amount,
                        days,
                        "same_counterparty" if same_party else "self_transfer",
                    )
                )
                break
    return pairs
