"""Unit & smoke tests for M15 Evaluation Harness (eval/metrics.py, eval/report.py, eval/run.py)."""

import hashlib
import re
import uuid
from decimal import Decimal
from pathlib import Path

from app.domain.enums import TxnCategory
from app.services.classifier import TxnLabel, TxnLabelBatch
from app.splitter.llm_fallback import LlmPageAnswer, LlmPageBatch
from eval.metrics import (
    CaseEvaluationInput,
    aggregate_evaluation,
    check_memo_numbers_grounded,
    evaluate_case,
)
from eval.run import run_evaluation
from synth.generate import generate_dataset


class _EvalClassifierStub:
    """Offline deterministic stand-in for splitter and classifier LLMs in harness smoke tests."""

    def __init__(self) -> None:
        self.calls = 0
        self._schema = None

    def with_structured_output(self, schema):
        clone = _EvalClassifierStub()
        clone._schema = schema
        clone.calls = self.calls
        return clone

    def invoke(self, messages, config=None):
        import json

        human = messages[-1][1]
        if self._schema is LlmPageBatch:
            answers = []
            for m in re.finditer(
                r'<untrusted_document page_number="(\d+)">\n(.*?)\n</untrusted_document>',
                human,
                re.DOTALL,
            ):
                pnum = int(m.group(1))
                text = " ".join(m.group(2).upper().split())
                doc_type = (
                    "OTHER"
                    if "COVER LETTER" in text
                    else (
                        "BANK_STATEMENT"
                        if any(
                            k in text
                            for k in ("BALANCE", "NEFT", "RTGS", "UPI", "NACH", "WITHDRAWAL")
                        )
                        else "UNKNOWN"
                    )
                )
                answers.append(
                    LlmPageAnswer(page_number=pnum, doc_type=doc_type, confidence="0.90")
                )
            return LlmPageBatch(pages=answers)

        start_tag = "<untrusted_document>\n"
        end_tag = "\n</untrusted_document>"
        body = human.split(start_tag, 1)[1].split(end_tag, 1)[0]
        items = [json.loads(line) for line in body.splitlines() if line.strip()]
        labels = [
            TxnLabel(
                id=item["id"],
                category=(
                    str(TxnCategory.OPERATING_REVENUE)
                    if item.get("direction") == "CREDIT"
                    else str(TxnCategory.SUPPLIER_PAYMENT)
                ),
                confidence="0.92",
            )
            for item in items
        ]
        return TxnLabelBatch(labels=labels)


def test_eval_metrics_computes_all_sc_measures_and_catches_invalid_citations_and_rogue_numbers():
    doc_id = str(uuid.uuid4())
    txn1_id = str(uuid.uuid4())
    txn2_id = str(uuid.uuid4())

    memo_valid = (
        "# Credit Review Memo\n| Monthly Revenue | ₹5,00,000.00 | ₹4,80,000.00 | -₹20,000.00 |\n"
    )
    valid_hash = hashlib.sha256(memo_valid.encode("utf-8")).hexdigest()
    allowed = [Decimal("500000"), Decimal("480000"), Decimal("-20000")]

    assert check_memo_numbers_grounded(memo_valid, valid_hash, allowed) is True
    memo_rogue = memo_valid + "\nExtra figure ₹9,99,999.00\n"
    assert check_memo_numbers_grounded(memo_rogue, None, allowed) is False

    case1 = evaluate_case(
        CaseEvaluationInput(
            case_id="case_0001",
            personas=["HIDDEN_EMI"],
            layout="L5",
            held_out_layout=True,
            duration_seconds=Decimal("1.250"),
            reached_human_gate=True,
            gt_pages=[
                {"page_number": 1, "doc_type": "BANK_STATEMENT", "source": "pdf_text"},
                {"page_number": 2, "doc_type": "APPLICATION_FORM", "source": "pdf_text"},
                {"page_number": 3, "doc_type": "BANK_STATEMENT", "source": "image"},
            ],
            pred_pages=[
                {"page_number": 1, "detected_type": "BANK_STATEMENT"},
                {"page_number": 2, "detected_type": "OTHER"},
            ],
            gt_transactions=[
                {
                    "row_index": 1,
                    "page_number": 1,
                    "txn_date": "2026-06-01",
                    "direction": "CREDIT",
                    "amount": "100000.00",
                    "category": "OPERATING_REVENUE",
                },
                {
                    "row_index": 2,
                    "page_number": 3,
                    "txn_date": "2026-06-02",
                    "direction": "DEBIT",
                    "amount": "25000.00",
                    "category": "EMI_REPAYMENT",
                },
            ],
            pred_transactions=[
                {
                    "id": txn1_id,
                    "document_id": doc_id,
                    "page_number": 1,
                    "txn_date": "2026-06-01",
                    "direction": "CREDIT",
                    "amount": "100000.00",
                    "category": "OPERATING_REVENUE",
                    "balance_check_ok": True,
                    "held_out": True,
                },
                {
                    "id": txn2_id,
                    "document_id": doc_id,
                    "page_number": 3,
                    "txn_date": "2026-06-02",
                    "direction": "DEBIT",
                    "amount": "25000.00",
                    "category": "UNCLASSIFIED",
                    "balance_check_ok": False,
                    "held_out": True,
                },
            ],
            gt_expected_metrics={
                "verified_monthly_revenue": "480000.00",
                "detected_emi_total": "25000.00",
            },
            pred_metrics={
                "verified_monthly_revenue": Decimal("480500.00"),
                "detected_emi_total": Decimal("25000.00"),
            },
            gt_planted_anomalies=[
                {"type": "HIDDEN_EMI", "expected_finding": "FND_REC_UNDISCLOSED_EMI"}
            ],
            gt_expected_incidental=["FND_POL_FOIR_EXCEEDED"],
            pred_findings=[
                {
                    "code": "FND_REC_UNDISCLOSED_EMI",
                    "severity": "HIGH",
                    "source": "RULE",
                    "citations": [
                        {"document_id": doc_id, "page_number": 1, "transaction_id": txn1_id}
                    ],
                    "values": {},
                },
                {
                    "code": "FND_EXTRA_FALSE_POSITIVE",
                    "severity": "LOW",
                    "source": "RULE",
                    # Page mismatch on txn citation -> invalid for SC-7.
                    "citations": [
                        {"document_id": doc_id, "page_number": 2, "transaction_id": txn1_id}
                    ],
                    "values": {},
                },
            ],
            valid_page_numbers={1, 2, 3},
            valid_document_ids={doc_id},
            txn_pages_by_id={txn1_id: 1, txn2_id: 3},
            memo_markdown=memo_valid,
            memo_hash=valid_hash,
            allowed_inr_values=allowed,
            label_mismatch_expected=True,
            label_mismatch_detected=True,
        )
    )

    assert case1.pages_correct == 1 and case1.pages_total == 2  # image p.3 excluded from SC-2
    assert case1.held_out_rows_ok == 1 and case1.held_out_rows_total == 2
    assert case1.image_rows_ok == 0 and case1.image_rows_total == 1
    assert case1.txn_matches == 1 and case1.txn_total == 2  # UNCLASSIFIED counts wrong
    assert case1.planted_detected == 1 and case1.planted_total == 1
    assert case1.findings_matched == 1 and case1.findings_total == 2
    assert case1.citations_valid == 1 and case1.citations_total == 2
    assert case1.memo_numbers_valid is True
    assert case1.revenue_within_half_pct is True
    assert case1.emi_matched is True

    agg = aggregate_evaluation([case1], audit_chain_intact=True, tamper_detected=True)
    by_id = {row["id"]: row for row in agg["sc_results"]}
    assert by_id["SC-2"]["actual"] == "0.5000"
    assert by_id["SC-3"]["actual"] == "0.5000"
    assert by_id["SC-4"]["actual"] == "0.5000"
    assert by_id["SC-5"]["actual"] == "1.0000"
    assert by_id["SC-6"]["actual"] == "0.5000"
    assert by_id["SC-7"]["actual"] == "0.5000"
    assert by_id["SC-8"]["actual"] == "1.0000"
    assert by_id["SC-9"]["actual"] == "1.0000"
    assert by_id["SC-10"]["actual"] == "1.0000"
    assert by_id["SC-11"]["actual"] == "0.0000"
    assert agg["confusion_matrix"]["EMI_REPAYMENT"]["UNCLASSIFIED"] == 1
    assert agg["extras"]["label_verification_recall"] == "1.0000"


def test_eval_harness_smoke_on_tiny_3_case_synthetic_dataset(tmp_path: Path):
    dataset_dir = generate_dataset(
        seed=99,
        count=3,
        name="eval_smoke",
        personas_arg="CLEAN,HIDDEN_EMI,FREQUENT_BOUNCES",
        months=6,
        layouts_arg="L1,L5,L6",
        out_dir=tmp_path,
    )
    reports_dir = tmp_path / "reports"
    stub_classifier = _EvalClassifierStub()

    summary, md_path, json_path = run_evaluation(
        dataset_dir=dataset_dir,
        llm_mode="stub",
        upload_mode="combined",
        limit=3,
        tag="pytest-smoke",
        reports_dir=reports_dir,
        llm_override=lambda _purpose: stub_classifier,
    )

    assert summary["case_count"] == 3
    assert md_path.exists() and json_path.exists()
    md_text = md_path.read_text(encoding="utf-8")
    assert "# LoanLens Evaluation Report — `eval_smoke`" in md_text
    assert "| SC-2 | Page classification accuracy |" in md_text

    by_id = {row["id"]: row for row in summary["sc_results"]}
    assert Decimal(by_id["SC-2"]["actual"]) >= Decimal("0.97")
    assert Decimal(by_id["SC-3"]["actual"]) >= Decimal("0.98")
    assert Decimal(by_id["SC-5"]["actual"]) >= Decimal("0.90")
    assert Decimal(by_id["SC-7"]["actual"]) == Decimal("1.0000")
    assert Decimal(by_id["SC-8"]["actual"]) == Decimal("1.0000")
    assert Decimal(by_id["SC-9"]["actual"]) == Decimal("1.0000")
