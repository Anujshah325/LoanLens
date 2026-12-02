"""
synth/ledger_sim.py
-------------------
Deterministic money-flow simulator producing arithmetically exact bank ledgers
and ground-truth expected metrics for each Phase-1 persona (M16 §4).
"""

import random
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

import yaml

from app.domain.enums import TxnCategory, TxnDirection
from app.engine.policy import validate_profile
from synth.personas import (
    PERSONA_EXPECTED_FINDINGS,
    FictionalIdentity,
    Persona,
    SyntheticBank,
    generate_fictional_identity,
    pick_counterparties,
)

_TWO_DP = Decimal("0.01")
_SIX_DP = Decimal("0.000001")


def _q2(val: Decimal) -> Decimal:
    return val.quantize(_TWO_DP, rounding=ROUND_HALF_UP)


def _q6(val: Decimal) -> Decimal:
    return val.quantize(_SIX_DP, rounding=ROUND_HALF_UP)


@dataclass(frozen=True, slots=True)
class SimulatedTransaction:
    row_index: int
    txn_date: date
    value_date: date
    narration: str
    reference: str
    direction: TxnDirection
    amount: Decimal
    balance: Decimal
    category: TxnCategory
    counterparty: str


@dataclass(frozen=True, slots=True)
class SimulatedCase:
    case_id: str
    seed: int
    personas: list[Persona]
    bank: SyntheticBank
    identity: FictionalIdentity
    account_holder_name: str
    period_start: date
    period_end: date
    months_covered: int
    opening_balance: Decimal
    closing_balance: Decimal
    transactions: list[SimulatedTransaction]
    declared: dict[str, object]
    expected_metrics: dict[str, object]
    planted_anomalies: list[dict[str, str]]
    expected_incidental: list[str]
    missing_bank_statement: bool


def _month_starts(end_year: int, end_month: int, months: int) -> list[date]:
    result: list[date] = []
    y, m = end_year, end_month
    for _ in range(months):
        result.append(date(y, m, 1))
        m -= 1
        if m == 0:
            m = 12
            y -= 1
    result.reverse()
    return result


def _last_day_of_month(d: date) -> date:
    if d.month == 12:
        return date(d.year, 12, 31)
    return date(d.year, d.month + 1, 1) - timedelta(days=1)


def _format_ref(rng: random.Random, prefix: str) -> str:
    return f"{prefix}{rng.randint(10000000, 99999999)}"


def simulate_case(
    *,
    case_id: str,
    seed: int,
    personas: list[Persona],
    bank: SyntheticBank,
    months: int = 12,
) -> SimulatedCase:
    """
    Simulate an MSME borrower's cash flows deterministically for the given persona(s).
    Guarantees exact running balances with Decimal arithmetic.
    """
    rng = random.Random(seed)
    identity = generate_fictional_identity(rng)
    customers, suppliers, hidden_lender = pick_counterparties(rng)

    persona_set = set(personas)
    actual_months = 4 if Persona.THIN_HISTORY in persona_set else months
    month_dates = _month_starts(2026, 9, actual_months)
    period_start = month_dates[0]
    period_end = _last_day_of_month(month_dates[-1])

    # Size band: monthly operating revenue roughly INR 3.5L to 9.5L
    target_monthly_rev = Decimal(rng.randint(350, 950)) * Decimal("1000.00")
    opening_balance = Decimal(rng.randint(150, 450)) * Decimal("1000.00")

    declared_emi = Decimal(rng.randint(15, 35)) * Decimal("1000.00")
    if Persona.HIDDEN_EMI in persona_set:
        hidden_emi_amount = Decimal(rng.randint(25, 55)) * Decimal("1000.00")
    else:
        hidden_emi_amount = Decimal("0.00")

    raw_events: list[tuple[date, TxnDirection, Decimal, TxnCategory, str, str, str]] = []
    # Tuple: (txn_date, direction, amount, category, narration, ref_prefix, counterparty)

    bounce_months = (
        sorted(rng.sample(range(actual_months), k=min(4, actual_months)))
        if Persona.FREQUENT_BOUNCES in persona_set
        else []
    )
    round_trip_months = (
        sorted(rng.sample(range(actual_months), k=min(4, actual_months)))
        if Persona.ROUND_TRIPPING in persona_set
        else []
    )
    owner_cap_months = (
        sorted(rng.sample(range(actual_months), k=min(4, actual_months)))
        if Persona.OWNER_CAPITAL_INFLATION in persona_set
        else []
    )

    # Planted patterns must clear the example-profile thresholds with margin, otherwise the
    # ground truth would claim findings the system correctly does NOT raise. Sizing is a
    # fraction f of total operating revenue over the window:
    #   owner capital f=0.40–0.60 → non-operating share f/(1+f) ≈ 0.29–0.38 (> 0.25) and
    #                              revenue shortfall vs declared ≈ 29–38% (> 15%, < 40% CRITICAL)
    #   round trips   f=0.25–0.40 → revenue shortfall ≈ 20–29% (> 15%)
    window_revenue = target_monthly_rev * Decimal(actual_months)
    owner_cap_per_month = (
        _round_thousand(
            window_revenue * Decimal(rng.randint(40, 60)) / Decimal(100) / len(owner_cap_months)
        )
        if owner_cap_months
        else Decimal("0.00")
    )
    round_trip_per_month = (
        _round_thousand(
            window_revenue * Decimal(rng.randint(25, 40)) / Decimal(100) / len(round_trip_months)
        )
        if round_trip_months
        else Decimal("0.00")
    )

    owner_cap_total = Decimal("0.00")
    round_trip_total = Decimal("0.00")

    for m_idx, m_start in enumerate(month_dates):
        # 6–8 customer receipts per month
        receipt_count = rng.randint(6, 8)
        if Persona.CASH_HEAVY in persona_set:
            # Split credits: ~50% cash deposits, ~50% digital operating receipts
            op_pool = _q2(target_monthly_rev * Decimal("0.50"))
            cash_pool = _q2(target_monthly_rev * Decimal("0.50"))
        else:
            op_pool = target_monthly_rev
            cash_pool = Decimal("0.00")

        for r_idx in range(receipt_count):
            day = min(28, 2 + r_idx * 3 + rng.randint(0, 2))
            txn_d = date(m_start.year, m_start.month, day)
            cust = customers[r_idx % len(customers)]
            share = _q2(op_pool / Decimal(receipt_count))
            # Jitter +/- 10% while keeping positive
            jitter = Decimal(rng.randint(90, 110)) / Decimal("100")
            amt = _q2(share * jitter)
            channel = rng.choice(("NEFT", "UPI", "RTGS", "IMPS"))
            narr = f"{channel}/CR/{cust.upper()}/INV-{m_start.strftime('%y%m')}{r_idx + 1:02d}"
            raw_events.append(
                (
                    txn_d,
                    TxnDirection.CREDIT,
                    amt,
                    TxnCategory.OPERATING_REVENUE,
                    narr,
                    channel,
                    cust,
                )
            )

        if cash_pool > Decimal("0.00"):
            for c_idx in range(3):
                day = min(28, 5 + c_idx * 8)
                txn_d = date(m_start.year, m_start.month, day)
                amt = _q2(cash_pool / Decimal(3))
                narr = f"CASH DEP BY SELF AT {bank.branch_name.split(',')[0].upper()}"
                raw_events.append(
                    (
                        txn_d,
                        TxnDirection.CREDIT,
                        amt,
                        TxnCategory.CASH_DEPOSIT,
                        narr,
                        "CSH",
                        "SELF",
                    )
                )

        # Monthly operating expenses (~65% of target_monthly_rev)
        for s_idx, sup in enumerate(suppliers):
            day = min(28, 4 + s_idx * 7)
            txn_d = date(m_start.year, m_start.month, day)
            jitter_sup = Decimal(rng.randint(90, 110)) / Decimal("100")
            amt = _q2(target_monthly_rev * Decimal("0.14") * jitter_sup)
            narr = f"NEFT/DR/{sup.upper()}/PO-{m_start.strftime('%m%y')}{s_idx + 1}"
            raw_events.append(
                (txn_d, TxnDirection.DEBIT, amt, TxnCategory.SUPPLIER_PAYMENT, narr, "NEFT", sup)
            )

        # Payroll & rent
        raw_events.append(
            (
                date(m_start.year, m_start.month, 7),
                TxnDirection.DEBIT,
                _q2(target_monthly_rev * Decimal("0.15")),
                TxnCategory.SALARY_PAYROLL,
                f"IMPS/SALARY PAYROLL {m_start.strftime('%b %Y').upper()}",
                "SAL",
                "PAYROLL",
            )
        )
        raw_events.append(
            (
                date(m_start.year, m_start.month, 10),
                TxnDirection.DEBIT,
                _q2(target_monthly_rev * Decimal("0.06")),
                TxnCategory.RENT_UTILITIES,
                "NEFT/DR/INDUSTRIAL SHED RENT & POWER",
                "RNT",
                "LANDLORD",
            )
        )

        # Declared EMI
        raw_events.append(
            (
                date(m_start.year, m_start.month, 5),
                TxnDirection.DEBIT,
                declared_emi,
                TxnCategory.EMI_REPAYMENT,
                "NACH-DR-SYNTHETIC TERM FINANCE-EMI",
                "ACH",
                "SYNTHETIC TERM FINANCE",
            )
        )

        # Hidden EMI persona
        if hidden_emi_amount > Decimal("0.00"):
            raw_events.append(
                (
                    date(m_start.year, m_start.month, 15),
                    TxnDirection.DEBIT,
                    hidden_emi_amount,
                    TxnCategory.EMI_REPAYMENT,
                    f"NACH-DR-{hidden_lender.upper()}-LOAN EMI",
                    "ACH",
                    hidden_lender,
                )
            )

        # Owner capital inflation persona
        if m_idx in owner_cap_months:
            cap_amt = owner_cap_per_month
            owner_cap_total += cap_amt
            raw_events.append(
                (
                    date(m_start.year, m_start.month, 18),
                    TxnDirection.CREDIT,
                    cap_amt,
                    TxnCategory.OWNER_CAPITAL,
                    f"NEFT/CR/CAPITAL INTRO OWN FUNDS {identity.applicant_name.upper()}",
                    "CAP",
                    identity.applicant_name,
                )
            )

        # Round tripping persona: credit from party X returned within 2 days
        if m_idx in round_trip_months:
            rt_amt = round_trip_per_month
            round_trip_total += rt_amt
            rt_party = "Vindhya Circular Trading Co"
            in_date = date(m_start.year, m_start.month, 12)
            out_date = date(m_start.year, m_start.month, 14)
            raw_events.append(
                (
                    in_date,
                    TxnDirection.CREDIT,
                    rt_amt,
                    TxnCategory.RELATED_PARTY_CREDIT,
                    f"RTGS/CR/{rt_party.upper()}/ADVANCE",
                    "RTG",
                    rt_party,
                )
            )
            raw_events.append(
                (
                    out_date,
                    TxnDirection.DEBIT,
                    rt_amt,
                    TxnCategory.RELATED_PARTY_DEBIT,
                    f"RTGS/DR/{rt_party.upper()}/REFUND",
                    "RTG",
                    rt_party,
                )
            )

        # Frequent bounces persona
        if m_idx in bounce_months:
            b_date = date(m_start.year, m_start.month, 20)
            b_amt = Decimal(rng.randint(15, 40)) * Decimal("1000.00")
            raw_events.append(
                (
                    b_date,
                    TxnDirection.DEBIT,
                    b_amt,
                    TxnCategory.BOUNCE_RETURN,
                    "CHQ/NACH RETURN INSUFFICIENT FUNDS",
                    "RTN",
                    "CLEARING",
                )
            )
            raw_events.append(
                (
                    b_date,
                    TxnDirection.DEBIT,
                    Decimal("590.00"),
                    # M07 rule 1: bounce *charges* are labelled BOUNCE_RETURN too; M08's
                    # bounce_count still counts only the returns (ref prefix "RTN").
                    TxnCategory.BOUNCE_RETURN,
                    "ECS/NACH RETURN CHARGES + GST",
                    "CHG",
                    bank.bank_name,
                )
            )

    # Sort chronologically (preserving insertion order for same-day items)
    raw_events.sort(key=lambda item: item[0])

    # Compute exact running balances, ensuring balance stays healthy on CLEAN runs
    # by adjusting opening_balance upward if any intermediate balance would go deeply negative.
    running = opening_balance
    min_running = running
    for _, direction, amt, _, _, _, _ in raw_events:
        running = running + amt if direction == TxnDirection.CREDIT else running - amt
        if running < min_running:
            min_running = running

    if min_running < Decimal("25000.00"):
        opening_balance = _q2(opening_balance + (Decimal("50000.00") - min_running))

    running = opening_balance
    transactions: list[SimulatedTransaction] = []
    op_rev_total = Decimal("0.00")
    cash_total = Decimal("0.00")
    total_credits = Decimal("0.00")
    bounce_count = 0

    for idx, (txn_d, direction, amt, cat, narr, ref_pfx, counterparty) in enumerate(
        raw_events, start=1
    ):
        running = _q2(running + amt if direction == TxnDirection.CREDIT else running - amt)
        if direction == TxnDirection.CREDIT:
            total_credits += amt
            if cat == TxnCategory.OPERATING_REVENUE:
                op_rev_total += amt
            elif cat == TxnCategory.CASH_DEPOSIT:
                cash_total += amt
        elif cat == TxnCategory.BOUNCE_RETURN and ref_pfx == "RTN":
            bounce_count += 1

        transactions.append(
            SimulatedTransaction(
                row_index=idx,
                txn_date=txn_d,
                value_date=txn_d,
                narration=narr,
                reference=_format_ref(rng, ref_pfx),
                direction=direction,
                amount=amt,
                balance=running,
                category=cat,
                counterparty=counterparty,
            )
        )

    verified_monthly_rev = _q2(op_rev_total / Decimal(actual_months))
    detected_emi_total = _q2(declared_emi + hidden_emi_amount)
    cash_share = (
        _q6(cash_total / total_credits) if total_credits > Decimal("0.00") else Decimal("0.000000")
    )

    # Declared monthly revenue reflects persona
    if Persona.OWNER_CAPITAL_INFLATION in persona_set:
        declared_monthly_rev = _q2(
            verified_monthly_rev + (owner_cap_total / Decimal(actual_months))
        )
    elif Persona.ROUND_TRIPPING in persona_set:
        declared_monthly_rev = _q2(
            verified_monthly_rev + (round_trip_total / Decimal(actual_months))
        )
    elif Persona.CASH_HEAVY in persona_set:
        # Borrower counts cash deposits in declared revenue (conservative rules exclude them)
        declared_monthly_rev = _q2(verified_monthly_rev + (cash_total / Decimal(actual_months)))
    else:
        # Honest declaration within +/- 3%
        delta_pct = Decimal(rng.randint(-3, 3)) / Decimal("100")
        declared_monthly_rev = _q2(verified_monthly_rev * (Decimal("1") + delta_pct))

    requested_amount = Decimal(rng.randint(8, 25)) * Decimal("100000.00")
    requested_tenure = rng.choice((12, 24, 36))
    requested_rate = Decimal("0.165000")

    account_holder_name = (
        identity.alternate_holder_name
        if Persona.NAME_MISMATCH in persona_set
        else identity.business_name
    )

    missing_bank = Persona.MISSING_DOCUMENT in persona_set
    derived = _derive_metrics(
        transactions=transactions,
        opening_balance=opening_balance,
        period_start=period_start,
        period_end=period_end,
        months=actual_months,
        declared_emi=declared_emi,
        detected_emi=detected_emi_total,
        requested_amount=requested_amount,
        tenure=requested_tenure,
        annual_rate=requested_rate,
    )
    fired = _expected_findings(
        derived=derived,
        declared_revenue=declared_monthly_rev,
        declared_emi=declared_emi,
        transactions=transactions,
        persona_set=persona_set,
        missing_bank=missing_bank,
    )

    planted_anomalies: list[dict[str, str]] = []
    for p in personas:
        for fnd in PERSONA_EXPECTED_FINDINGS[p]:
            planted_anomalies.append({"type": p.value, "expected_finding": fnd})

    # Every planted finding must actually be raised under the example thresholds; if not,
    # the persona is too weak (or an impossible combination such as MISSING_DOCUMENT + a
    # bank-statement persona) and the ground truth would be wrong. Fail loudly.
    not_firing = sorted({a["expected_finding"] for a in planted_anomalies} - fired)
    if not_firing:
        raise ValueError(
            f"{case_id}: personas {[p.value for p in personas]} plant {not_firing}, which the "
            "example-profile thresholds would not raise. Strengthen the persona or drop the combo."
        )
    planted_codes = {a["expected_finding"] for a in planted_anomalies}
    expected_incidental = sorted(fired - planted_codes)

    declared = {
        "external_ref": f"SYN-{case_id.upper()}",
        "policy_profile_key": "working_capital_small",
        "business_name": identity.business_name,
        "applicant_name": identity.applicant_name,
        "declared_pan": identity.pan,
        "declared_gstin": identity.gstin,
        "requested_amount": str(requested_amount),
        "requested_tenure_months": requested_tenure,
        "requested_interest_rate_annual": str(requested_rate),
        "declared_monthly_revenue": str(declared_monthly_rev),
        "declared_annual_turnover": str(_q2(declared_monthly_rev * Decimal("12"))),
        "declared_existing_emi_total": str(_q2(declared_emi)),
        "loan_purpose": "Working capital expansion",
    }

    # Keys follow the M08 metric catalogue so M15 can compare them directly. When the bank
    # statement is deliberately left out, nothing bank-based is computable (M08 §2: None,
    # never a stand-in value).
    if missing_bank:
        expected_metrics: dict[str, object] = {
            "window_months": 0,
            "verified_monthly_revenue": None,
            "detected_emi_total": None,
            "bounce_count": None,
            "cash_deposit_ratio": None,
            "non_operating_credit_ratio": None,
            "proposed_emi": str(derived["proposed_emi"]),
            "foir_ratio": None,
        }
    else:
        expected_metrics = {
            "window_months": actual_months,
            "verified_monthly_revenue": str(verified_monthly_rev),
            "detected_emi_total": str(detected_emi_total),
            "bounce_count": bounce_count,
            "cash_deposit_ratio": str(cash_share),
            "non_operating_credit_ratio": str(derived["non_operating_credit_ratio"]),
            "proposed_emi": str(derived["proposed_emi"]),
            "foir_ratio": str(derived["foir_ratio"]),
            "average_daily_balance": str(derived["average_daily_balance"]),
            "top_customer_concentration_ratio": str(derived["concentration"]),
            "opening_balance": str(opening_balance),
            "closing_balance": str(running),
        }

    return SimulatedCase(
        case_id=case_id,
        seed=seed,
        personas=personas,
        bank=bank,
        identity=identity,
        account_holder_name=account_holder_name,
        period_start=period_start,
        period_end=period_end,
        months_covered=actual_months,
        opening_balance=opening_balance,
        closing_balance=running,
        transactions=transactions,
        declared=declared,
        expected_metrics=expected_metrics,
        planted_anomalies=planted_anomalies,
        expected_incidental=expected_incidental,
        missing_bank_statement=missing_bank,
    )


# ---------------------------------------------------------------------------
# Expected findings (ground truth) under the EXAMPLE policy profile
# ---------------------------------------------------------------------------
# Thresholds come from the real example policy profile (M11), so the generator's answer keys
# and the engine can never drift apart. The one value not in profiles is the ₹1,00,000
# owner-capital inflow trigger, which M09 §5.2 fixes in the finding definition itself.
EXAMPLE_PROFILE_PATH = (
    Path(__file__).resolve().parent.parent / "policies" / "profiles" / "working_capital_small.yaml"
)
OWNER_CAPITAL_INFLOW_MIN = Decimal("100000")


def _load_example_thresholds(path: Path = EXAMPLE_PROFILE_PATH) -> dict[str, Decimal]:
    spec = validate_profile(yaml.safe_load(path.read_text(encoding="utf-8")), source=str(path))
    tol, lim, met = spec.tolerances, spec.limits, spec.metrics
    return {
        "declared_revenue_pct": tol.declared_revenue_pct,
        "emi_abs": tol.emi_abs,
        "emi_pct": tol.emi_pct,
        "non_operating_credit_ratio_max": lim.non_operating_credit_ratio_max,
        "cash_deposit_ratio_max": lim.cash_deposit_ratio_max,
        "bounce_count_medium": Decimal(lim.bounce_count_medium),
        "foir_max": lim.foir_max,
        "abb_to_emi_min": lim.abb_to_emi_min,
        "negative_balance_days_max": Decimal(lim.negative_balance_days_max),
        "revenue_volatility_max": lim.revenue_volatility_max,
        "customer_concentration_max": lim.customer_concentration_max,
        "min_months_required": Decimal(met.min_months_required),
        "owner_capital_inflow_min": OWNER_CAPITAL_INFLOW_MIN,
    }


EXAMPLE_THRESHOLDS: dict[str, Decimal] = _load_example_thresholds()

_NON_OPERATING = frozenset(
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


def _round_thousand(val: Decimal) -> Decimal:
    return (val / Decimal(1000)).quantize(Decimal("1"), rounding=ROUND_HALF_UP) * Decimal("1000.00")


def _amortised_emi(principal: Decimal, annual_rate: Decimal, months: int) -> Decimal:
    """Standard EMI formula (M08 §4.3), Decimal only."""
    r = annual_rate / Decimal(12)
    if r == 0:
        return _q2(principal / Decimal(months))
    factor = (Decimal(1) + r) ** months
    return _q2(principal * r * factor / (factor - Decimal(1)))


def _derive_metrics(
    *,
    transactions: list["SimulatedTransaction"],
    opening_balance: Decimal,
    period_start: date,
    period_end: date,
    months: int,
    declared_emi: Decimal,
    detected_emi: Decimal,
    requested_amount: Decimal,
    tenure: int,
    annual_rate: Decimal,
) -> dict[str, Decimal]:
    """Compute the M08 metrics the expected findings depend on, from the simulated ledger."""
    credits = [t for t in transactions if t.direction == TxnDirection.CREDIT]
    total_credits = sum((t.amount for t in credits), Decimal("0"))
    non_op = sum((t.amount for t in credits if t.category in _NON_OPERATING), Decimal("0"))
    op = [t for t in credits if t.category == TxnCategory.OPERATING_REVENUE]
    op_total = sum((t.amount for t in op), Decimal("0"))

    monthly: dict[str, Decimal] = {}
    for t in op:
        key = t.txn_date.strftime("%Y-%m")
        monthly[key] = monthly.get(key, Decimal("0")) + t.amount
    series = list(monthly.values()) or [Decimal("0")]
    mean = sum(series, Decimal("0")) / Decimal(len(series))
    variance = sum(((v - mean) ** 2 for v in series), Decimal("0")) / Decimal(len(series))
    volatility = (variance.sqrt() / mean) if mean > 0 else Decimal("0")

    by_party: dict[str, Decimal] = {}
    for t in op:
        by_party[t.counterparty] = by_party.get(t.counterparty, Decimal("0")) + t.amount
    concentration = (max(by_party.values()) / op_total) if op_total > 0 else Decimal("0")

    # End-of-day balances, carried forward across days without transactions.
    eod: dict[date, Decimal] = {}
    for t in transactions:
        eod[t.txn_date] = t.balance
    day, bal = period_start, opening_balance
    total_bal, days, negative_days = Decimal("0"), 0, 0
    while day <= period_end:
        bal = eod.get(day, bal)
        total_bal += bal
        days += 1
        negative_days += 1 if bal < 0 else 0
        day += timedelta(days=1)
    abb = total_bal / Decimal(days) if days else Decimal("0")

    proposed = _amortised_emi(requested_amount, annual_rate, tenure)
    existing = max(declared_emi, detected_emi)
    verified = op_total / Decimal(months)
    foir = (existing + proposed) / verified if verified > 0 else Decimal("0")
    return {
        "non_operating_credit_ratio": _q6(non_op / total_credits) if total_credits else Decimal(0),
        "cash_deposit_ratio": _q6(
            sum((t.amount for t in credits if t.category == TxnCategory.CASH_DEPOSIT), Decimal(0))
            / total_credits
        )
        if total_credits
        else Decimal(0),
        "verified_monthly_revenue": _q2(verified),
        "volatility": volatility,
        "concentration": _q6(concentration),
        "average_daily_balance": _q2(abb),
        "negative_balance_days": Decimal(negative_days),
        "proposed_emi": proposed,
        "existing_emi_used": existing,
        "foir_ratio": _q6(foir),
        "abb_to_emi": abb / (existing + proposed),
    }


def _expected_findings(
    *,
    derived: dict[str, Decimal],
    declared_revenue: Decimal,
    declared_emi: Decimal,
    transactions: list["SimulatedTransaction"],
    persona_set: set[Persona],
    missing_bank: bool,
) -> set[str]:
    """Finding codes the system should raise for this case (strict thresholds, as in M09)."""
    th = EXAMPLE_THRESHOLDS
    if missing_bank:
        # No bank statement → no window, no income basis (M09 §5.2/§5.3).
        return {
            "FND_DOC_MISSING_REQUIRED",
            "FND_BANK_INSUFFICIENT_HISTORY",
            "FND_POL_INCOME_NOT_COMPUTABLE",
        }

    fired: set[str] = set()
    verified = derived["verified_monthly_revenue"]
    if declared_revenue > 0 and (declared_revenue - verified) / declared_revenue * 100 > th[
        "declared_revenue_pct"
    ]:
        fired.add("FND_REC_DECLARED_REVENUE_MISMATCH")
    if declared_revenue > 0 and (verified - declared_revenue) / declared_revenue * 100 > 50:
        fired.add("FND_REC_DECLARED_REVENUE_UNDERSTATED")
    detected = derived["existing_emi_used"]
    if (detected - declared_emi) > th["emi_abs"] and (
        declared_emi == 0 or (detected - declared_emi) / declared_emi * 100 > th["emi_pct"]
    ):
        fired.add("FND_REC_UNDISCLOSED_EMI")
    if derived["non_operating_credit_ratio"] > th["non_operating_credit_ratio_max"]:
        fired.add("FND_BANK_HIGH_NON_OPERATING_CREDITS")
    if any(
        t.category == TxnCategory.OWNER_CAPITAL and t.amount >= th["owner_capital_inflow_min"]
        for t in transactions
    ):
        fired.add("FND_BANK_OWNER_CAPITAL_AS_INFLOW")
    if derived["cash_deposit_ratio"] > th["cash_deposit_ratio_max"]:
        fired.add("FND_BANK_HIGH_CASH_DEPOSITS")
    # Count returns only, not the charge rows that follow them (M08 bounce_count).
    returns = sum(
        1
        for t in transactions
        if t.category == TxnCategory.BOUNCE_RETURN and "CHARGE" not in t.narration.upper()
    )
    if returns >= th["bounce_count_medium"]:
        fired.add("FND_BANK_BOUNCES")
    if Persona.ROUND_TRIPPING in persona_set:
        fired.add("FND_BANK_ROUND_TRIPPING")
    if derived["negative_balance_days"] > th["negative_balance_days_max"]:
        fired.add("FND_BANK_NEGATIVE_BALANCE_DAYS")
    if derived["abb_to_emi"] < th["abb_to_emi_min"]:
        fired.add("FND_BANK_LOW_AVERAGE_BALANCE")
    if derived["volatility"] > th["revenue_volatility_max"]:
        fired.add("FND_BANK_REVENUE_VOLATILITY")
    if derived["concentration"] > th["customer_concentration_max"]:
        fired.add("FND_BANK_CUSTOMER_CONCENTRATION")
    months = len({t.txn_date.strftime("%Y-%m") for t in transactions})
    if Decimal(months) < th["min_months_required"]:
        fired.add("FND_BANK_INSUFFICIENT_HISTORY")
    if derived["foir_ratio"] > th["foir_max"]:
        fired.add("FND_POL_FOIR_EXCEEDED")
    if Persona.NAME_MISMATCH in persona_set:
        fired.add("FND_ID_NAME_MISMATCH")
    return fired
