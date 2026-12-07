"""
eval/metrics.py
---------------
Pure SC-1..SC-11 metric computation for the M15 evaluation harness (no DB, no LLM, Decimal math).
"""

import hashlib
import re
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from app.domain.enums import TxnCategory
from app.services.memo import format_inr

_INR_TOKEN_RE = re.compile(r"-?₹[0-9,]+\.[0-9]{2}")
_SYSTEM_SOURCE = "SYSTEM"
_ZERO = Decimal("0")
_ONE = Decimal("1")
_HALF_PCT = Decimal("0.005")
_TWO_PCT = Decimal("0.02")

# Phase 1 bank-only packs omit GST/ITR PDFs which are scheduled for Phase 2.
_PHASE1_DEFERRED_MISSING_DOCS = frozenset({"GST_RETURN", "ITR"})


@dataclass(frozen=True)
class CaseEvaluationInput:
    """Normalized inputs for evaluating one LoanLens case against synthetic ground truth."""

    case_id: str
    personas: list[str]
    layout: str
    held_out_layout: bool
    duration_seconds: Decimal
    reached_human_gate: bool
    gt_pages: list[dict[str, Any]]
    pred_pages: list[dict[str, Any]]
    gt_transactions: list[dict[str, Any]]
    pred_transactions: list[dict[str, Any]]
    gt_expected_metrics: dict[str, Any]
    pred_metrics: dict[str, Decimal | None]
    gt_planted_anomalies: list[dict[str, Any]]
    gt_expected_incidental: list[str]
    pred_findings: list[dict[str, Any]]
    valid_page_numbers: set[int]
    valid_document_ids: set[str]
    txn_pages_by_id: dict[str, int]
    memo_markdown: str | None = None
    memo_hash: str | None = None
    allowed_inr_values: list[Decimal] = field(default_factory=list)
    label_mismatch_expected: bool | None = None
    label_mismatch_detected: bool | None = None


@dataclass(frozen=True)
class CaseEvalResult:
    """Per-case evaluation breakdown."""

    case_id: str
    personas: list[str]
    layout: str
    held_out_layout: bool
    duration_seconds: Decimal
    reached_human_gate: bool
    pages_correct: int
    pages_total: int
    held_out_rows_ok: int
    held_out_rows_total: int
    image_rows_ok: int
    image_rows_total: int
    txn_matches: int
    txn_total: int
    txn_pairs: list[tuple[str, str]]
    planted_total: int
    planted_detected: int
    missed_planted: list[str]
    findings_total: int
    findings_matched: int
    false_positives: list[str]
    phase1_deferred_fp_count: int
    citations_total: int
    citations_valid: int
    invalid_citation_codes: list[str]
    memo_numbers_valid: bool
    revenue_within_half_pct: bool | None
    emi_matched: bool | None
    label_mismatch_expected: bool | None
    label_mismatch_detected: bool | None

    @property
    def error_score(self) -> int:
        return (
            len(self.missed_planted) * 10
            + len(self.invalid_citation_codes) * 10
            + (self.held_out_rows_total - self.held_out_rows_ok) * 5
            + (0 if self.memo_numbers_valid else 20)
            + (self.pages_total - self.pages_correct) * 2
            + len(self.false_positives)
            + (self.txn_total - self.txn_matches)
        )


def _dec(val: Any) -> Decimal | None:
    if val is None or val == "":
        return None
    if isinstance(val, Decimal):
        return val
    return Decimal(str(val))


def _ratio_dec(num: int, den: int) -> Decimal | None:
    if den <= 0:
        return None
    return (Decimal(num) / Decimal(den)).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)


def _percentile_dec(values: list[Decimal], pct: Decimal) -> Decimal | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = int(((pct / Decimal("100")) * Decimal(len(ordered) - 1)).to_integral_value(ROUND_HALF_UP))
    return ordered[min(idx, len(ordered) - 1)].quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)


def check_memo_numbers_grounded(
    memo_markdown: str | None,
    memo_hash: str | None,
    allowed_inr_values: list[Decimal],
) -> bool:
    """Verify SC-8: memo hash matches content and all INR currency literals trace to inputs."""
    if not memo_markdown:
        return False
    expected_hash = hashlib.sha256(memo_markdown.encode("utf-8")).hexdigest()
    if memo_hash is not None and memo_hash != expected_hash:
        return False

    allowed_tokens = {format_inr(v) for v in allowed_inr_values}
    # Always allow zero as a legitimate zero difference / 0.00 value.
    allowed_tokens.add(format_inr(_ZERO))
    tokens = _INR_TOKEN_RE.findall(memo_markdown)
    return all(tok in allowed_tokens for tok in tokens)


def _citation_is_valid(
    cit: dict[str, Any],
    *,
    valid_pages: set[int],
    valid_docs: set[str],
    txn_pages_by_id: dict[str, int],
) -> bool:
    if not isinstance(cit, dict) or not cit:
        return False

    page_num = cit.get("page_number")
    doc_id = cit.get("document_id")
    txn_id = cit.get("transaction_id")
    field_name = cit.get("field")

    if doc_id is not None and str(doc_id) not in valid_docs:
        return False
    if page_num is not None and int(page_num) not in valid_pages:
        return False
    if txn_id is not None:
        tid = str(txn_id)
        if tid not in txn_pages_by_id:
            return False
        if page_num is not None and txn_pages_by_id[tid] != int(page_num):
            return False
        return True
    if page_num is not None:
        return True
    return bool(field_name)


def _finding_has_valid_citations(
    finding: dict[str, Any],
    *,
    valid_pages: set[int],
    valid_docs: set[str],
    txn_pages_by_id: dict[str, int],
) -> bool:
    citations = finding.get("citations") or []
    if not citations:
        return False
    return all(
        _citation_is_valid(
            c,
            valid_pages=valid_pages,
            valid_docs=valid_docs,
            txn_pages_by_id=txn_pages_by_id,
        )
        for c in citations
    )


def _align_transactions(
    gt_txns: list[dict[str, Any]],
    pred_txns: list[dict[str, Any]],
) -> list[tuple[str, str]]:
    """Align ground-truth transactions to extracted rows by (date, direction, amount)."""
    buckets: dict[tuple[str, str, Decimal], list[str]] = defaultdict(list)
    for row in pred_txns:
        amt = _dec(row.get("amount"))
        if amt is None:
            continue
        key = (
            str(row.get("txn_date") or ""),
            str(row.get("direction") or "").upper(),
            amt.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
        )
        cat = str(row.get("category") or TxnCategory.UNCLASSIFIED).upper()
        buckets[key].append(cat)

    pairs: list[tuple[str, str]] = []
    for gt in gt_txns:
        amt = _dec(gt.get("amount"))
        gt_cat = str(gt.get("category") or TxnCategory.UNCLASSIFIED).upper()
        if amt is None:
            pairs.append((gt_cat, str(TxnCategory.UNCLASSIFIED)))
            continue
        key = (
            str(gt.get("txn_date") or ""),
            str(gt.get("direction") or "").upper(),
            amt.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
        )
        matches = buckets.get(key)
        pred_cat = matches.pop(0) if matches else str(TxnCategory.UNCLASSIFIED)
        pairs.append((gt_cat, pred_cat))
    return pairs


def evaluate_case(inp: CaseEvaluationInput) -> CaseEvalResult:
    """Compute M15 §3.2 evaluation metrics for a single case."""
    pred_page_by_num = {int(p["page_number"]): p for p in inp.pred_pages}
    pages_total = 0
    pages_correct = 0
    image_pages: set[int] = set()
    for gt_p in inp.gt_pages:
        pnum = int(gt_p["page_number"])
        src = str(gt_p.get("source") or "pdf_text")
        if src == "image":
            image_pages.add(pnum)
            continue
        pages_total += 1
        pred_p = pred_page_by_num.get(pnum)
        if pred_p and str(pred_p.get("detected_type")) == str(gt_p.get("doc_type")):
            pages_correct += 1

    held_out_rows_total = 0
    held_out_rows_ok = 0
    image_rows_total = 0
    image_rows_ok = 0
    for row in inp.pred_transactions:
        is_ok = bool(row.get("balance_check_ok") is True)
        if row.get("held_out"):
            held_out_rows_total += 1
            if is_ok:
                held_out_rows_ok += 1
        if int(row.get("page_number") or 0) in image_pages:
            image_rows_total += 1
            if is_ok:
                image_rows_ok += 1

    txn_pairs = _align_transactions(inp.gt_transactions, inp.pred_transactions)
    txn_total = len(txn_pairs)
    txn_matches = sum(
        1
        for gt_c, pred_c in txn_pairs
        if gt_c == pred_c and pred_c != str(TxnCategory.UNCLASSIFIED)
    )

    non_system_findings = [f for f in inp.pred_findings if f.get("source") != _SYSTEM_SOURCE]
    actual_codes = {str(f["code"]) for f in non_system_findings}

    planted_codes = [str(a["expected_finding"]) for a in inp.gt_planted_anomalies]
    missed_planted = [code for code in planted_codes if code not in actual_codes]
    planted_detected = len(planted_codes) - len(missed_planted)

    allowed_codes = set(planted_codes) | {str(c) for c in inp.gt_expected_incidental}
    if inp.label_mismatch_expected:
        allowed_codes.add("FND_DOC_TYPE_MISMATCH")

    findings_matched = 0
    false_positives: list[str] = []
    phase1_deferred_fp = 0
    for f in non_system_findings:
        code = str(f["code"])
        if code in allowed_codes:
            findings_matched += 1
        else:
            false_positives.append(code)
            vals = f.get("values") or {}
            if (
                code == "FND_DOC_MISSING_REQUIRED"
                and vals.get("doc_type") in _PHASE1_DEFERRED_MISSING_DOCS
            ):
                phase1_deferred_fp += 1

    citations_total = len(inp.pred_findings)
    invalid_citation_codes: list[str] = []
    for f in inp.pred_findings:
        if not _finding_has_valid_citations(
            f,
            valid_pages=inp.valid_page_numbers,
            valid_docs=inp.valid_document_ids,
            txn_pages_by_id=inp.txn_pages_by_id,
        ):
            invalid_citation_codes.append(str(f.get("code")))
    citations_valid = citations_total - len(invalid_citation_codes)

    memo_ok = check_memo_numbers_grounded(inp.memo_markdown, inp.memo_hash, inp.allowed_inr_values)

    rev_within_half: bool | None = None
    gt_rev = _dec(inp.gt_expected_metrics.get("verified_monthly_revenue"))
    pred_rev = inp.pred_metrics.get("verified_monthly_revenue")
    if gt_rev is not None and gt_rev > _ZERO:
        if pred_rev is None:
            rev_within_half = False
        else:
            rel_err = abs(pred_rev - gt_rev) / gt_rev
            rev_within_half = rel_err <= _HALF_PCT

    emi_matched: bool | None = None
    gt_emi = _dec(inp.gt_expected_metrics.get("detected_emi_total"))
    pred_emi = inp.pred_metrics.get("detected_emi_total")
    if gt_emi is not None:
        if pred_emi is None:
            emi_matched = False
        elif gt_emi == _ZERO:
            emi_matched = abs(pred_emi) <= Decimal("100.00")
        else:
            emi_matched = (abs(pred_emi - gt_emi) / gt_emi) <= _TWO_PCT

    return CaseEvalResult(
        case_id=inp.case_id,
        personas=list(inp.personas),
        layout=inp.layout,
        held_out_layout=inp.held_out_layout,
        duration_seconds=inp.duration_seconds,
        reached_human_gate=inp.reached_human_gate,
        pages_correct=pages_correct,
        pages_total=pages_total,
        held_out_rows_ok=held_out_rows_ok,
        held_out_rows_total=held_out_rows_total,
        image_rows_ok=image_rows_ok,
        image_rows_total=image_rows_total,
        txn_matches=txn_matches,
        txn_total=txn_total,
        txn_pairs=txn_pairs,
        planted_total=len(planted_codes),
        planted_detected=planted_detected,
        missed_planted=missed_planted,
        findings_total=len(non_system_findings),
        findings_matched=findings_matched,
        false_positives=false_positives,
        phase1_deferred_fp_count=phase1_deferred_fp,
        citations_total=citations_total,
        citations_valid=citations_valid,
        invalid_citation_codes=invalid_citation_codes,
        memo_numbers_valid=memo_ok,
        revenue_within_half_pct=rev_within_half,
        emi_matched=emi_matched,
        label_mismatch_expected=inp.label_mismatch_expected,
        label_mismatch_detected=inp.label_mismatch_detected,
    )


def _str_or_none(val: Decimal | None) -> str | None:
    return str(val) if val is not None else None


def aggregate_evaluation(
    cases: list[CaseEvalResult],
    *,
    audit_chain_intact: bool | None = None,
    tamper_detected: bool | None = None,
) -> dict[str, Any]:
    """Aggregate case evaluations into SC-1..SC-11 targets, confusion matrix, and persona stats."""
    durations = [c.duration_seconds for c in cases]
    p50_sec = _percentile_dec(durations, Decimal("50"))
    p95_sec = _percentile_dec(durations, Decimal("95"))
    mean_sec = (
        (sum(durations, _ZERO) / Decimal(len(durations))).quantize(Decimal("0.001"), ROUND_HALF_UP)
        if durations
        else None
    )

    pages_ok = sum(c.pages_correct for c in cases)
    pages_tot = sum(c.pages_total for c in cases)
    sc2 = _ratio_dec(pages_ok, pages_tot)

    held_ok = sum(c.held_out_rows_ok for c in cases)
    held_tot = sum(c.held_out_rows_total for c in cases)
    sc3 = _ratio_dec(held_ok, held_tot)

    txn_ok = sum(c.txn_matches for c in cases)
    txn_tot = sum(c.txn_total for c in cases)
    sc4 = _ratio_dec(txn_ok, txn_tot)

    confusion: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    gt_counts: Counter[str] = Counter()
    pred_counts: Counter[str] = Counter()
    tp_counts: Counter[str] = Counter()
    for c in cases:
        for gt_cat, pred_cat in c.txn_pairs:
            confusion[gt_cat][pred_cat] += 1
            gt_counts[gt_cat] += 1
            pred_counts[pred_cat] += 1
            if gt_cat == pred_cat and pred_cat != str(TxnCategory.UNCLASSIFIED):
                tp_counts[gt_cat] += 1

    per_label: dict[str, dict[str, Any]] = {}
    for label in sorted(set(gt_counts) | set(pred_counts)):
        tp = tp_counts[label]
        sup = gt_counts[label]
        p_tot = pred_counts[label]
        per_label[label] = {
            "support": sup,
            "precision": _str_or_none(_ratio_dec(tp, p_tot)),
            "recall": _str_or_none(_ratio_dec(tp, sup)),
        }

    planted_det = sum(c.planted_detected for c in cases)
    planted_tot = sum(c.planted_total for c in cases)
    sc5 = _ratio_dec(planted_det, planted_tot)

    fnd_matched = sum(c.findings_matched for c in cases)
    fnd_tot = sum(c.findings_total for c in cases)
    sc6 = _ratio_dec(fnd_matched, fnd_tot)
    deferred_fps = sum(c.phase1_deferred_fp_count for c in cases)
    sc6_bank_scope = _ratio_dec(fnd_matched, max(0, fnd_tot - deferred_fps))

    cit_ok = sum(c.citations_valid for c in cases)
    cit_tot = sum(c.citations_total for c in cases)
    sc7 = _ratio_dec(cit_ok, cit_tot)

    memo_ok = sum(1 for c in cases if c.memo_numbers_valid)
    sc8 = _ratio_dec(memo_ok, len(cases))

    gate_ok = sum(1 for c in cases if c.reached_human_gate)
    sc9 = _ratio_dec(gate_ok, len(cases))

    sc10: Decimal | None = None
    if audit_chain_intact is not None:
        clean_ok = audit_chain_intact and (tamper_detected if tamper_detected is not None else True)
        sc10 = Decimal("1.0000") if clean_ok else _ZERO

    img_ok = sum(c.image_rows_ok for c in cases)
    img_tot = sum(c.image_rows_total for c in cases)
    sc11 = _ratio_dec(img_ok, img_tot)

    rev_checked = [
        c.revenue_within_half_pct for c in cases if c.revenue_within_half_pct is not None
    ]
    rev_acc = _ratio_dec(sum(1 for r in rev_checked if r), len(rev_checked))

    emi_checked = [c.emi_matched for c in cases if c.emi_matched is not None]
    emi_acc = _ratio_dec(sum(1 for e in emi_checked if e), len(emi_checked))

    lbl_expected_cases = [c for c in cases if c.label_mismatch_expected is True]
    lbl_clean_cases = [c for c in cases if c.label_mismatch_expected is False]
    lbl_recall = _ratio_dec(
        sum(1 for c in lbl_expected_cases if c.label_mismatch_detected), len(lbl_expected_cases)
    )
    lbl_false_alarm = _ratio_dec(
        sum(1 for c in lbl_clean_cases if c.label_mismatch_detected), len(lbl_clean_cases)
    )

    persona_buckets: dict[str, list[CaseEvalResult]] = defaultdict(list)
    for c in cases:
        for p in c.personas or ["UNKNOWN"]:
            persona_buckets[p].append(c)

    per_persona: dict[str, dict[str, Any]] = {}
    for persona, bucket in sorted(persona_buckets.items()):
        p_tot = sum(x.planted_total for x in bucket)
        p_det = sum(x.planted_detected for x in bucket)
        f_tot = sum(x.findings_total for x in bucket)
        f_mat = sum(x.findings_matched for x in bucket)
        per_persona[persona] = {
            "cases": len(bucket),
            "planted_recall": _str_or_none(_ratio_dec(p_det, p_tot)),
            "finding_precision": _str_or_none(_ratio_dec(f_mat, f_tot)),
            "human_gate_rate": _str_or_none(
                _ratio_dec(sum(1 for x in bucket if x.reached_human_gate), len(bucket))
            ),
        }

    sc_rows = [
        {
            "id": "SC-1",
            "measure": "Time to IN_REVIEW (p95s / target < 600s)",
            "actual": _str_or_none(p95_sec),
            "target": "< 600.0",
            "passed": (p95_sec < Decimal("600")) if p95_sec is not None else None,
        },
        {
            "id": "SC-2",
            "measure": "Page classification accuracy",
            "actual": _str_or_none(sc2),
            "target": ">= 0.9700",
            "passed": (sc2 >= Decimal("0.97")) if sc2 is not None else None,
        },
        {
            "id": "SC-3",
            "measure": "Balance pass rate (held-out layouts)",
            "actual": _str_or_none(sc3),
            "target": ">= 0.9800",
            "passed": (sc3 >= Decimal("0.98")) if sc3 is not None else None,
        },
        {
            "id": "SC-4",
            "measure": "Transaction classification accuracy",
            "actual": _str_or_none(sc4),
            "target": ">= 0.9500",
            "passed": (sc4 >= Decimal("0.95")) if sc4 is not None else None,
        },
        {
            "id": "SC-5",
            "measure": "Planted anomaly recall",
            "actual": _str_or_none(sc5),
            "target": ">= 0.9000",
            "passed": (sc5 >= Decimal("0.90")) if sc5 is not None else None,
        },
        {
            "id": "SC-6",
            "measure": "Finding precision (all Phase-1 findings)",
            "actual": _str_or_none(sc6),
            "target": ">= 0.8000",
            "passed": (sc6 >= Decimal("0.80")) if sc6 is not None else None,
        },
        {
            "id": "SC-7",
            "measure": "Citation validity",
            "actual": _str_or_none(sc7),
            "target": ">= 1.0000",
            "passed": (sc7 >= _ONE) if sc7 is not None else None,
        },
        {
            "id": "SC-8",
            "measure": "Code-computed memo numbers",
            "actual": _str_or_none(sc8),
            "target": ">= 1.0000",
            "passed": (sc8 >= _ONE) if sc8 is not None else None,
        },
        {
            "id": "SC-9",
            "measure": "Human gate coverage",
            "actual": _str_or_none(sc9),
            "target": ">= 1.0000",
            "passed": (sc9 >= _ONE) if sc9 is not None else None,
        },
        {
            "id": "SC-10",
            "measure": "Audit chain integrity (+ tamper test)",
            "actual": _str_or_none(sc10),
            "target": "1.0000",
            "passed": (sc10 >= _ONE) if sc10 is not None else None,
        },
        {
            "id": "SC-11",
            "measure": "Vision transcription balance pass rate",
            "actual": _str_or_none(sc11),
            "target": ">= 0.9500",
            "passed": (sc11 >= Decimal("0.95")) if sc11 is not None else None,
        },
    ]

    worst_errors = [
        {
            "case_id": c.case_id,
            "personas": c.personas,
            "layout": c.layout,
            "error_score": c.error_score,
            "missed_planted": c.missed_planted,
            "false_positives": c.false_positives,
            "invalid_citations": c.invalid_citation_codes,
            "page_misses": c.pages_total - c.pages_correct,
            "txn_misses": c.txn_total - c.txn_matches,
        }
        for c in sorted(cases, key=lambda x: (-x.error_score, x.case_id))[:20]
        if c.error_score > 0
    ]

    return {
        "case_count": len(cases),
        "timing": {
            "p50_seconds": _str_or_none(p50_sec),
            "p95_seconds": _str_or_none(p95_sec),
            "mean_seconds": _str_or_none(mean_sec),
        },
        "sc_results": sc_rows,
        "extras": {
            "finding_precision_excluding_phase2_missing_docs": _str_or_none(sc6_bank_scope),
            "verified_revenue_within_0_5_pct": _str_or_none(rev_acc),
            "emi_detection_match_rate": _str_or_none(emi_acc),
            "label_verification_recall": _str_or_none(lbl_recall),
            "label_verification_false_alarm": _str_or_none(lbl_false_alarm),
            "audit_chain_intact": audit_chain_intact,
            "audit_tamper_detected": tamper_detected,
        },
        "per_persona": per_persona,
        "per_label": per_label,
        "confusion_matrix": {k: dict(v) for k, v in sorted(confusion.items())},
        "worst_errors": worst_errors,
    }


def make_synthetic_uuid(seed_key: str) -> uuid.UUID:
    """Deterministic UUID helper for offline eval harnesses."""
    return uuid.uuid5(uuid.UUID("7b3c9d10-12a4-4e6f-9c8a-0f1e2d3c4b5a"), seed_key)
