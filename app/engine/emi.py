"""
app/engine/emi.py
-----------------
EMI detection and loan amortisation (M08 §4.3). Pure, Decimal only.
"""

import uuid
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, localcontext
from statistics import median

from app.domain.enums import TxnCategory
from app.engine.inputs import ClassifiedTxn, MetricParams

MIN_INTERVAL_DAYS = 25
MAX_INTERVAL_DAYS = 35
ACTIVE_WITHIN_DAYS = 40
_BOUNCE_TAGS = frozenset({"BOUNCE_PATTERN", "BOUNCE_CHARGE"})


@dataclass(frozen=True)
class DetectedEmi:
    counterparty_key: str
    monthly_amount: Decimal  # median of the series
    occurrences: int
    first_date: date
    last_date: date
    transaction_ids: tuple[uuid.UUID, ...]
    active: bool


def amortised_emi(principal: Decimal, annual_rate: Decimal, months: int) -> Decimal:
    """P·r·(1+r)^n / ((1+r)^n − 1) with r = annual_rate / 12; P/n when r = 0. Unrounded,
    28-digit Decimal precision."""
    if months <= 0:
        raise ValueError("months must be > 0")
    with localcontext() as ctx:
        ctx.prec = 28
        r = annual_rate / Decimal(12)
        if r == 0:
            return principal / Decimal(months)
        factor = (Decimal(1) + r) ** months
        return principal * r * factor / (factor - Decimal(1))


def _is_candidate(t: ClassifiedTxn) -> bool:
    """EMI candidates: debits labelled EMI or tagged NACH/ECS or loan-ish. Bounced
    instruments and their charges are never EMIs: monthly 'NACH RETURN CHARGES' carry the
    NACH_ECS tag and a fixed amount, and would otherwise look exactly like a loan EMI."""
    if t.is_credit or t.category == TxnCategory.BOUNCE_RETURN or _BOUNCE_TAGS & set(t.rule_tags):
        return False
    return (
        t.category == TxnCategory.EMI_REPAYMENT
        or "NACH_ECS" in t.rule_tags
        or "LOAN_HINT" in t.rule_tags
    )


def _within(amount: Decimal, reference: Decimal, tolerance_pct: Decimal) -> bool:
    return abs(amount - reference) <= reference * tolerance_pct / Decimal(100)


def _amount_clusters(
    txns: list[ClassifiedTxn], tolerance_pct: Decimal
) -> list[list[ClassifiedTxn]]:
    """Group by similar amount (two loans with one lender have different EMIs)."""
    clusters: list[list[ClassifiedTxn]] = []
    for t in sorted(txns, key=lambda x: x.amount):
        if clusters and _within(
            t.amount, Decimal(median(x.amount for x in clusters[-1])), tolerance_pct
        ):
            clusters[-1].append(t)
        else:
            clusters.append([t])
    return clusters


def _chains(txns: list[ClassifiedTxn]) -> list[list[ClassifiedTxn]]:
    """Split a date-sorted cluster into runs whose consecutive gaps are 25–35 days. A gap
    longer than 35 days (a missed month) ends the run; a debit sooner than 25 days after the
    previous one is skipped (e.g. a re-presented instrument), not chained."""
    runs: list[list[ClassifiedTxn]] = []
    for t in sorted(txns, key=lambda x: (x.txn_date, x.row_index)):
        if runs:
            gap = (t.txn_date - runs[-1][-1].txn_date).days
            if MIN_INTERVAL_DAYS <= gap <= MAX_INTERVAL_DAYS:
                runs[-1].append(t)
                continue
            if gap < MIN_INTERVAL_DAYS:
                continue
        runs.append([t])
    return runs


def detect_emis(
    txns: list[ClassifiedTxn], params: MetricParams, *, window_start: date, window_end: date
) -> list[DetectedEmi]:
    """Recurring loan debits in the window plus up to 2 months before it (M08 §4.3)."""
    lookback = window_start - timedelta(days=62)
    by_party: dict[str, list[ClassifiedTxn]] = {}
    for t in txns:
        if lookback <= t.txn_date <= window_end and t.counterparty_key and _is_candidate(t):
            by_party.setdefault(t.counterparty_key, []).append(t)

    found: list[DetectedEmi] = []
    for party in sorted(by_party):
        for cluster in _amount_clusters(by_party[party], params.emi_amount_tolerance_pct):
            for run in _chains(cluster):
                amounts = [t.amount for t in run]
                mid = Decimal(median(amounts))
                if len(run) < params.emi_min_occurrences or not all(
                    _within(a, mid, params.emi_amount_tolerance_pct) for a in amounts
                ):
                    continue
                last = run[-1].txn_date
                found.append(
                    DetectedEmi(
                        counterparty_key=party,
                        monthly_amount=mid,
                        occurrences=len(run),
                        first_date=run[0].txn_date,
                        last_date=last,
                        transaction_ids=tuple(t.id for t in run),
                        active=0 <= (window_end - last).days <= ACTIVE_WITHIN_DAYS,
                    )
                )
    return found
