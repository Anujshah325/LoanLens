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
from eval.stats import Interval, bootstrap_ratio_interval, wilson_interval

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
    # EV-03 breakdowns (pages read by AI vision, all bank rows, which finding codes matched).
    image_pages_correct: int = 0
    image_pages_total: int = 0
    bank_rows_ok: int = 0
    bank_rows_total: int = 0
    matched_codes: list[str] = field(default_factory=list)
    planted_codes: list[str] = field(default_factory=list)
    # EV-02 LLM usage and cost (filled by the harness from `eval.cost.summarize_case_usage`).
    llm_calls: int = 0
    llm_failed_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_inr: Decimal | None = None
    unpriced_models: tuple[str, ...] = ()
    llm_by_purpose: dict[str, dict[str, int]] = field(default_factory=dict)
    # Set when the pipeline refused the pack before analysis (e.g. no readable text).
    rejected_reason: str | None = None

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
    image_pages_total = 0
    image_pages_correct = 0
    image_pages: set[int] = set()
    for gt_p in inp.gt_pages:
        pnum = int(gt_p["page_number"])
        src = str(gt_p.get("source") or "pdf_text")
        pred_p = pred_page_by_num.get(pnum)
        is_correct = bool(pred_p and str(pred_p.get("detected_type")) == str(gt_p.get("doc_type")))
        if src == "image":
            # SC-2 stays text-page only (as defined in M15); image pages are reported apart.
            image_pages.add(pnum)
            image_pages_total += 1
            image_pages_correct += int(is_correct)
            continue
        pages_total += 1
        pages_correct += int(is_correct)

    held_out_rows_total = 0
    held_out_rows_ok = 0
    image_rows_total = 0
    image_rows_ok = 0
    bank_rows_total = len(inp.pred_transactions)
    bank_rows_ok = sum(1 for r in inp.pred_transactions if r.get("balance_check_ok") is True)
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
    matched_codes: list[str] = []
    false_positives: list[str] = []
    phase1_deferred_fp = 0
    for f in non_system_findings:
        code = str(f["code"])
        if code in allowed_codes:
            findings_matched += 1
            matched_codes.append(code)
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
        image_pages_correct=image_pages_correct,
        image_pages_total=image_pages_total,
        bank_rows_ok=bank_rows_ok,
        bank_rows_total=bank_rows_total,
        matched_codes=matched_codes,
        planted_codes=planted_codes,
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

    # SC-8 checks the numbers in a memo; packs refused before analysis have no memo to check
    # (they already count against SC-9 and are listed under `rejected_cases`).
    analysed = [c for c in cases if c.rejected_reason is None]
    memo_ok = sum(1 for c in analysed if c.memo_numbers_valid)
    sc8 = _ratio_dec(memo_ok, len(analysed))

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

    _attach_intervals(sc_rows, cases)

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
            "rejected_cases": len(cases) - len(analysed),
            "rejected_reasons": dict(
                Counter(c.rejected_reason for c in cases if c.rejected_reason is not None)
            ),
        },
        "per_persona": per_persona,
        "per_label": per_label,
        "confusion_matrix": {k: dict(v) for k, v in sorted(confusion.items())},
        "worst_errors": worst_errors,
        "per_layout": _per_layout(cases),
        "per_source": _per_source(cases),
        "per_finding_code": _per_finding_code(cases),
        "cost": _cost_summary(cases),
    }


def _interval_specs(cases: list[CaseEvalResult]) -> dict[str, tuple[Interval | None, str]]:
    """95% interval and a sample-size label for each ratio-type success criterion."""

    def boot(pairs: list[tuple[int, int]], unit: str) -> tuple[Interval | None, str]:
        total = sum(d for _, d in pairs)
        contributing = sum(1 for _, d in pairs if d > 0)
        return bootstrap_ratio_interval(pairs), f"{total} {unit} / {contributing} cases"

    n = len(cases)
    analysed = [c for c in cases if c.rejected_reason is None]
    return {
        "SC-2": boot([(c.pages_correct, c.pages_total) for c in cases], "pages"),
        "SC-3": boot([(c.held_out_rows_ok, c.held_out_rows_total) for c in cases], "rows"),
        "SC-4": boot([(c.txn_matches, c.txn_total) for c in cases], "transactions"),
        "SC-5": boot([(c.planted_detected, c.planted_total) for c in cases], "anomalies"),
        "SC-6": boot([(c.findings_matched, c.findings_total) for c in cases], "findings"),
        "SC-7": boot([(c.citations_valid, c.citations_total) for c in cases], "findings"),
        "SC-8": (
            wilson_interval(sum(1 for c in analysed if c.memo_numbers_valid), len(analysed)),
            f"{len(analysed)} analysed cases",
        ),
        "SC-9": (wilson_interval(sum(1 for c in cases if c.reached_human_gate), n), f"{n} cases"),
        "SC-11": boot([(c.image_rows_ok, c.image_rows_total) for c in cases], "rows"),
    }


def _attach_intervals(sc_rows: list[dict[str, Any]], cases: list[CaseEvalResult]) -> None:
    """
    Add `ci_low`, `ci_high`, `sample` and `meets_target_at_95` to each SC row. A ">=" target
    is only counted as met with confidence when the interval's lower bound clears it.
    """
    specs = _interval_specs(cases) if cases else {}
    for row in sc_rows:
        interval, sample = specs.get(row["id"], (None, None))
        row["ci_low"] = str(interval[0]) if interval else None
        row["ci_high"] = str(interval[1]) if interval else None
        row["sample"] = sample
        target = str(row.get("target", ""))
        threshold = Decimal(target[2:].strip()) if target.startswith(">=") else None
        if interval and threshold is not None and threshold < _ONE:
            row["meets_target_at_95"] = interval[0] >= threshold
        else:
            # 100% targets (SC-7/8/9) are invariants: one failure is a bug, judged on the
            # observed value. A lower bound can never reach exactly 1.0, so it is not used.
            row["meets_target_at_95"] = None


def _ratio_str(num: int, den: int) -> str | None:
    return _str_or_none(_ratio_dec(num, den))


def _per_layout(cases: list[CaseEvalResult]) -> dict[str, dict[str, Any]]:
    buckets: dict[str, list[CaseEvalResult]] = defaultdict(list)
    for c in cases:
        buckets[c.layout].append(c)
    return {
        layout: {
            "cases": len(b),
            "held_out": any(c.held_out_layout for c in b),
            "page_accuracy": _ratio_str(
                sum(c.pages_correct + c.image_pages_correct for c in b),
                sum(c.pages_total + c.image_pages_total for c in b),
            ),
            "balance_pass_rate": _ratio_str(
                sum(c.bank_rows_ok for c in b), sum(c.bank_rows_total for c in b)
            ),
            "txn_accuracy": _ratio_str(sum(c.txn_matches for c in b), sum(c.txn_total for c in b)),
        }
        for layout, b in sorted(buckets.items())
    }


def _per_source(cases: list[CaseEvalResult]) -> dict[str, dict[str, Any]]:
    text_rows_ok = sum(c.bank_rows_ok - c.image_rows_ok for c in cases)
    text_rows = sum(c.bank_rows_total - c.image_rows_total for c in cases)
    return {
        "pdf_text": {
            "pages": sum(c.pages_total for c in cases),
            "page_accuracy": _ratio_str(
                sum(c.pages_correct for c in cases), sum(c.pages_total for c in cases)
            ),
            "bank_rows": text_rows,
            "balance_pass_rate": _ratio_str(text_rows_ok, text_rows),
        },
        "image": {
            "pages": sum(c.image_pages_total for c in cases),
            "page_accuracy": _ratio_str(
                sum(c.image_pages_correct for c in cases),
                sum(c.image_pages_total for c in cases),
            ),
            "bank_rows": sum(c.image_rows_total for c in cases),
            "balance_pass_rate": _ratio_str(
                sum(c.image_rows_ok for c in cases), sum(c.image_rows_total for c in cases)
            ),
        },
    }


def _per_finding_code(cases: list[CaseEvalResult]) -> dict[str, dict[str, Any]]:
    """
    Per finding code: correct raises (`tp`), raises nobody expected (`fp`), planted anomalies
    it should have caught and did not (`fn`). Feeds the EV-05 error analysis.
    """
    tp: Counter[str] = Counter()
    fp: Counter[str] = Counter()
    planted: Counter[str] = Counter()
    missed: Counter[str] = Counter()
    for c in cases:
        tp.update(c.matched_codes)
        fp.update(c.false_positives)
        planted.update(c.planted_codes)
        missed.update(c.missed_planted)
    out: dict[str, dict[str, Any]] = {}
    for code in sorted(set(tp) | set(fp) | set(planted)):
        out[code] = {
            "tp": tp[code],
            "fp": fp[code],
            "fn": missed[code],
            "precision": _ratio_str(tp[code], tp[code] + fp[code]),
            "recall": _ratio_str(planted[code] - missed[code], planted[code]),
        }
    return out


def _inr_str(value: Decimal | None) -> str | None:
    return None if value is None else str(value.quantize(Decimal("0.01"), ROUND_HALF_UP))


def _cost_summary(cases: list[CaseEvalResult]) -> dict[str, Any]:
    """Tokens, calls, latency per purpose and ₹ per application (EV-02)."""
    priced = [c for c in cases if c.cost_inr is not None]
    costs = [c.cost_inr for c in priced if c.cost_inr is not None]
    priced_pages = sum(c.pages_total + c.image_pages_total for c in priced)
    total_cost = sum(costs, _ZERO)
    by_purpose: dict[str, dict[str, int]] = defaultdict(
        lambda: {
            "calls": 0,
            "failed_calls": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "latency_ms": 0,
        }
    )
    for c in cases:
        for purpose, stats in c.llm_by_purpose.items():
            for key, val in stats.items():
                by_purpose[purpose][key] += int(val)
    purpose_rows = {
        purpose: {
            **stats,
            "latency_ms_mean": (
                str((Decimal(stats["latency_ms"]) / Decimal(stats["calls"])).quantize(_ONE))
                if stats["calls"]
                else None
            ),
        }
        for purpose, stats in sorted(by_purpose.items())
    }
    n = len(cases)
    tokens = sum(c.input_tokens + c.output_tokens for c in cases)
    return {
        "llm_calls_total": sum(c.llm_calls for c in cases),
        "llm_failed_calls_total": sum(c.llm_failed_calls for c in cases),
        "input_tokens_total": sum(c.input_tokens for c in cases),
        "output_tokens_total": sum(c.output_tokens for c in cases),
        "tokens_per_case_mean": (str((Decimal(tokens) / Decimal(n)).quantize(_ONE)) if n else None),
        "cases_priced": len(priced),
        "cases_unpriced": n - len(priced),
        "unpriced_models": sorted({m for c in cases for m in c.unpriced_models}),
        "inr_total_priced": str(total_cost.quantize(Decimal("0.01"))) if priced else None,
        "inr_per_case_mean": (
            str((total_cost / Decimal(len(priced))).quantize(Decimal("0.01"))) if priced else None
        ),
        "inr_per_case_p50": _inr_str(_percentile_dec(costs, Decimal("50"))),
        "inr_per_case_p95": _inr_str(_percentile_dec(costs, Decimal("95"))),
        "inr_per_page_mean": (
            str((total_cost / Decimal(priced_pages)).quantize(Decimal("0.0001")))
            if priced and priced_pages
            else None
        ),
        "by_purpose": purpose_rows,
    }


def make_synthetic_uuid(seed_key: str) -> uuid.UUID:
    """Deterministic UUID helper for offline eval harnesses."""
    return uuid.uuid5(uuid.UUID("7b3c9d10-12a4-4e6f-9c8a-0f1e2d3c4b5a"), seed_key)
