"""Unit tests for the M16 synthetic data generator (P1-02)."""

import hashlib
import json
import random
from decimal import Decimal
from pathlib import Path

import pdfplumber
import pytest

from app.domain.enums import DocumentType, TxnCategory, TxnDirection
from synth.docs.builders import assemble_case_documents
from synth.generate import generate_dataset
from synth.ground_truth import canonical_ground_truth_json
from synth.ledger_sim import simulate_case
from synth.personas import (
    PHASE1_PERSONAS,
    REAL_BANK_DENYLIST,
    SYNTHETIC_BANKS,
    Persona,
)


def test_determinism_same_seed_produces_identical_ground_truth_and_text(tmp_path: Path):
    out_a = generate_dataset(seed=42, count=4, name="run_a", months=4, out_dir=tmp_path)
    out_b = generate_dataset(seed=42, count=4, name="run_b", months=4, out_dir=tmp_path)

    for i in range(1, 5):
        cid = f"case_{i:04d}"
        gt_a = (out_a / f"{cid}.ground_truth.json").read_bytes()
        gt_b = (out_b / f"{cid}.ground_truth.json").read_bytes()
        assert hashlib.sha256(gt_a).hexdigest() == hashlib.sha256(gt_b).hexdigest()

        with (
            pdfplumber.open(out_a / f"{cid}.pdf") as pdf_a,
            pdfplumber.open(out_b / f"{cid}.pdf") as pdf_b,
        ):
            assert len(pdf_a.pages) == len(pdf_b.pages)
            for pa, pb in zip(pdf_a.pages, pdf_b.pages, strict=True):
                assert pa.extract_text() == pb.extract_text()


@pytest.mark.parametrize("layout_id", list(SYNTHETIC_BANKS.keys()))
def test_running_balances_are_exact_across_all_six_layouts(layout_id: str):
    bank = SYNTHETIC_BANKS[layout_id]
    sim = simulate_case(
        case_id=f"bal_{layout_id}",
        seed=101,
        personas=[Persona.CLEAN],
        bank=bank,
        months=6,
    )
    running = sim.opening_balance
    for txn in sim.transactions:
        if txn.direction == TxnDirection.CREDIT:
            running += txn.amount
        else:
            running -= txn.amount
        assert txn.balance == running
    assert running == sim.closing_balance

    combined_pdf, gt, per_doc, manifest = assemble_case_documents(sim, random.Random(101))
    assert gt["held_out_layout"] is (layout_id in {"L5", "L6"})
    assert len(gt["transactions"]) == len(sim.transactions)
    assert any(d["doc_type"] == DocumentType.BANK_STATEMENT.value for d in gt["documents"])
    assert "bank_statement.pdf" in per_doc
    assert len(manifest) >= 2
    assert len(combined_pdf) > 1000


def test_every_persona_produces_its_planted_pattern():
    # CLEAN
    clean = simulate_case(
        case_id="c_clean",
        seed=7,
        personas=[Persona.CLEAN],
        bank=SYNTHETIC_BANKS["L1"],
        months=12,
    )
    assert clean.expected_metrics["bounce_count"] == 0
    assert clean.planted_anomalies == []
    declared_rev = Decimal(str(clean.declared["declared_monthly_revenue"]))
    verified_rev = Decimal(str(clean.expected_metrics["verified_monthly_revenue"]))
    assert abs(declared_rev - verified_rev) / verified_rev <= Decimal("0.05")

    # OWNER_CAPITAL_INFLATION
    cap = simulate_case(
        case_id="c_cap",
        seed=8,
        personas=[Persona.OWNER_CAPITAL_INFLATION],
        bank=SYNTHETIC_BANKS["L1"],
        months=12,
    )
    assert any(t.category == TxnCategory.OWNER_CAPITAL for t in cap.transactions)
    assert Decimal(str(cap.declared["declared_monthly_revenue"])) > Decimal(
        str(cap.expected_metrics["verified_monthly_revenue"])
    )

    # HIDDEN_EMI
    emi = simulate_case(
        case_id="c_emi",
        seed=9,
        personas=[Persona.HIDDEN_EMI],
        bank=SYNTHETIC_BANKS["L2"],
        months=12,
    )
    assert Decimal(str(emi.expected_metrics["detected_emi_total"])) > Decimal(
        str(emi.declared["declared_existing_emi_total"])
    )

    # ROUND_TRIPPING
    rt = simulate_case(
        case_id="c_rt",
        seed=10,
        personas=[Persona.ROUND_TRIPPING],
        bank=SYNTHETIC_BANKS["L2"],
        months=12,
    )
    rt_credits = [t for t in rt.transactions if t.category == TxnCategory.RELATED_PARTY_CREDIT]
    rt_debits = [t for t in rt.transactions if t.category == TxnCategory.RELATED_PARTY_DEBIT]
    assert len(rt_credits) >= 2 and len(rt_debits) == len(rt_credits)

    # FREQUENT_BOUNCES
    bnc = simulate_case(
        case_id="c_bnc",
        seed=11,
        personas=[Persona.FREQUENT_BOUNCES],
        bank=SYNTHETIC_BANKS["L3"],
        months=12,
    )
    assert 3 <= int(bnc.expected_metrics["bounce_count"]) <= 6

    # CASH_HEAVY
    csh = simulate_case(
        case_id="c_csh",
        seed=12,
        personas=[Persona.CASH_HEAVY],
        bank=SYNTHETIC_BANKS["L4"],
        months=12,
    )
    assert Decimal("0.35") <= Decimal(str(csh.expected_metrics["cash_deposit_ratio"])) <= Decimal(
        "0.65"
    )

    # MISSING_DOCUMENT
    miss = simulate_case(
        case_id="c_miss",
        seed=13,
        personas=[Persona.MISSING_DOCUMENT],
        bank=SYNTHETIC_BANKS["L1"],
        months=12,
    )
    assert miss.missing_bank_statement is True
    _, miss_gt, miss_files, _ = assemble_case_documents(miss, random.Random(13))
    assert "bank_statement.pdf" not in miss_files
    assert not any(d["doc_type"] == "BANK_STATEMENT" for d in miss_gt["documents"])

    # THIN_HISTORY
    thin = simulate_case(
        case_id="c_thin",
        seed=14,
        personas=[Persona.THIN_HISTORY],
        bank=SYNTHETIC_BANKS["L1"],
        months=12,
    )
    assert thin.months_covered == 4

    # NAME_MISMATCH
    nm = simulate_case(
        case_id="c_nm",
        seed=15,
        personas=[Persona.NAME_MISMATCH],
        bank=SYNTHETIC_BANKS["L1"],
        months=12,
    )
    assert nm.account_holder_name != nm.identity.business_name


def test_combined_personas_and_no_real_bank_names():
    combo = simulate_case(
        case_id="c_combo",
        seed=77,
        personas=[Persona.HIDDEN_EMI, Persona.FREQUENT_BOUNCES],
        bank=SYNTHETIC_BANKS["L5"],
        months=12,
    )
    finding_codes = {item["expected_finding"] for item in combo.planted_anomalies}
    assert "FND_REC_UNDISCLOSED_EMI" in finding_codes
    assert "FND_BANK_BOUNCES" in finding_codes
    assert str(combo.declared["declared_pan"]).startswith("ZZ")

    for bank in SYNTHETIC_BANKS.values():
        for real_name in REAL_BANK_DENYLIST:
            assert real_name.lower() not in bank.bank_name.lower()


def test_default_persona_mix_covers_all_phase1_personas(tmp_path: Path):
    out_dir = generate_dataset(seed=42, count=15, name="mix_test", months=4, out_dir=tmp_path)
    manifest = json.loads((out_dir / "dataset.json").read_text(encoding="utf-8"))
    assert manifest["case_count"] == 15
    assert set(manifest["persona_mix"].keys()) == {p.value for p in PHASE1_PERSONAS}
    assert canonical_ground_truth_json(manifest)


# --- Ground-truth consistency with the example policy (added in P1-02 review) ------------
# The answer key must claim exactly the findings the system should raise; otherwise M15
# would score a correct system as wrong.

_BANK = SYNTHETIC_BANKS["L1"]


def _sim(personas: list[Persona], seed: int):
    return simulate_case(case_id="gt", seed=seed, personas=personas, bank=_BANK, months=12)


@pytest.mark.parametrize("seed", range(20, 30))
def test_owner_capital_inflation_clears_both_thresholds(seed: int):
    sim = _sim([Persona.OWNER_CAPITAL_INFLATION], seed)
    declared = Decimal(sim.declared["declared_monthly_revenue"])
    verified = Decimal(sim.expected_metrics["verified_monthly_revenue"])
    assert (declared - verified) / declared * 100 > 15  # FND_REC_DECLARED_REVENUE_MISMATCH
    assert Decimal(sim.expected_metrics["non_operating_credit_ratio"]) > Decimal("0.25")


@pytest.mark.parametrize("seed", range(30, 40))
def test_round_tripping_shortfall_clears_revenue_threshold(seed: int):
    sim = _sim([Persona.ROUND_TRIPPING], seed)
    declared = Decimal(sim.declared["declared_monthly_revenue"])
    verified = Decimal(sim.expected_metrics["verified_monthly_revenue"])
    assert (declared - verified) / declared * 100 > 15


def test_cash_heavy_expects_revenue_mismatch_as_incidental():
    sim = _sim([Persona.CASH_HEAVY], 12)
    assert "FND_REC_DECLARED_REVENUE_MISMATCH" in sim.expected_incidental


def test_missing_bank_statement_has_no_bank_metrics_and_expects_not_computable():
    sim = _sim([Persona.MISSING_DOCUMENT], 13)
    assert sim.expected_metrics["verified_monthly_revenue"] is None
    assert sim.expected_metrics["window_months"] == 0
    assert set(sim.expected_incidental) == {
        "FND_BANK_INSUFFICIENT_HISTORY",
        "FND_POL_INCOME_NOT_COMPUTABLE",
    }


def test_bounce_charges_are_labelled_bounce_return_but_not_counted():
    sim = _sim([Persona.FREQUENT_BOUNCES], 11)
    bounce_rows = [t for t in sim.transactions if "RETURN" in t.narration.upper()]
    assert bounce_rows and all(t.category == TxnCategory.BOUNCE_RETURN for t in bounce_rows)
    charges = [t for t in bounce_rows if "CHARGE" in t.narration.upper()]
    assert sim.expected_metrics["bounce_count"] == len(bounce_rows) - len(charges)


def test_expected_metric_keys_follow_m08_catalogue():
    sim = _sim([Persona.CLEAN], 5)
    assert {"window_months", "cash_deposit_ratio", "verified_monthly_revenue"} <= set(
        sim.expected_metrics
    )
    assert not {"months_covered", "cash_deposit_share"} & set(sim.expected_metrics)


def test_impossible_persona_combination_fails_loudly():
    # Without a bank statement, a hidden EMI can never be detected → generator must refuse.
    with pytest.raises(ValueError, match="would not raise"):
        _sim([Persona.MISSING_DOCUMENT, Persona.HIDDEN_EMI], 14)


@pytest.mark.parametrize("persona", [p for p in PHASE1_PERSONAS if p != Persona.CLEAN])
def test_planted_and_incidental_never_overlap(persona: Persona):
    sim = _sim([persona], 50)
    planted = {a["expected_finding"] for a in sim.planted_anomalies}
    assert planted and not planted & set(sim.expected_incidental)
