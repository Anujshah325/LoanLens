"""Unit tests for the M06 bank statement extractor (P1-07). No database needed."""

import json
from datetime import date
from decimal import Decimal
from pathlib import Path

import pdfplumber
import pytest
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import Paragraph, SimpleDocTemplate, Table, TableStyle

from app.domain.enums import ExtractionStatus, TxnDirection
from app.extractors.bank_statement import (
    BankRow,
    ExtractionResult,
    counterparty_key,
    dedupe_statements,
    extract_bank_statement,
    mask_digits,
    parse_header,
    rule_tags,
)
from app.extractors.bank_tables import map_header, map_header_cell, mapping_complete
from app.extractors.common import mask_account, parse_amount, parse_date

# --- parsers -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("1,23,456.78", "123456.78"),
        ("123456.78", "123456.78"),
        ("₹ 1,234", "1234"),
        ("Rs. 1,234.00", "1234.00"),
        ("Rs.1,234.00", "1234.00"),
        ("INR 1234", "1234"),
        ("1,234.00 Cr", "1234.00"),
        ("1,234.00Cr", "1234.00"),
        ("1,234.00 Dr", "-1234.00"),
        ("(1,234.00)", "-1234.00"),
        ("-1,234.00", "-1234.00"),
        ("INR -50.00", "-50.00"),
        ("", None),
        ("-", None),
        ("—", None),
        ("abc", None),
        ("12,34,5.6.7", None),
        (None, None),
    ],
)
def test_parse_amount(text, expected):
    result = parse_amount(text)
    assert (str(result) if result is not None else None) == expected


def test_parse_amount_keeps_exact_digits():
    value = parse_amount("0.10")
    assert value == Decimal("0.10") and value.as_tuple().exponent == -2


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("03/10/2025", date(2025, 10, 3)),
        ("03-10-2025", date(2025, 10, 3)),
        ("03.10.2025", date(2025, 10, 3)),
        ("03/10/25", date(2025, 10, 3)),
        ("03-Oct-2025", date(2025, 10, 3)),
        ("03 Oct 25", date(2025, 10, 3)),
        ("2025-10-03", date(2025, 10, 3)),
        ("3 October 2025", date(2025, 10, 3)),
        ("31/02/2025", None),
        ("NEFT/CR/ABC", None),
        ("", None),
    ],
)
def test_parse_date_is_day_first(text, expected):
    assert parse_date(text) == expected


def test_mask_account():
    assert mask_account("9000 8344 9536") == "XXXX9536"
    assert mask_account("12") is None


# --- header mapping ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("header", "field"),
    [
        ("Date", "date"),
        ("Txn Date", "date"),
        ("Post Dt", "date"),
        ("Posting Date", "date"),
        ("Value Dt", "value_date"),
        ("Value Date", "value_date"),
        ("Narration", "narration"),
        ("Particulars", "narration"),
        ("Description", "narration"),
        ("Details", "narration"),
        ("Ref No.", "reference"),
        ("Chq/Ref", "reference"),
        ("Ref", "reference"),
        ("Debit", "debit"),
        ("Withdrawal", "debit"),
        ("Debit Amt", "debit"),
        ("Withdrawal (Rs.)", "debit"),
        ("Credit", "credit"),
        ("Deposit (Rs.)", "credit"),
        ("Credit Amt", "credit"),
        ("Amount", "amount"),
        ("Amount (INR)", "amount"),
        ("Dr/Cr", "dr_cr"),
        ("Dr / Cr", "dr_cr"),
        ("Balance", "balance"),
        ("Closing Balance", "balance"),
        ("Running Balance", "balance"),
        ("Balance (Rs.)", "balance"),
        ("Branch Code", None),
    ],
)
def test_header_synonyms(header, field):
    assert map_header_cell(header) == field


def test_value_date_before_posting_date_is_mapped_by_name_not_position():
    mapping = map_header(["Value Dt", "Post Dt", "Narration", "Debit Amt", "Credit Amt", "Bal"])
    assert mapping[0] == "value_date" and mapping[1] == "date"
    assert mapping_complete(mapping)


def test_mapping_needs_a_direction():
    assert not mapping_complete({0: "date", 1: "narration", 2: "amount", 3: "balance"})
    assert mapping_complete({0: "date", 1: "narration", 2: "amount", 3: "dr_cr"})


# --- derived fields ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("narration", "key"),
    [
        ("UPI/CR/MALABAR HARDWARE MART/INV-251001", "MALABAR HARDWARE MART"),
        ("NEFT/DR/SHIVALIK KRAFT PAPER/PO-10251", "SHIVALIK KRAFT PAPER"),
        ("NACH-DR-SYNTHETIC TERM FINANCE-EMI", "SYNTHETIC TERM FINANCE-EMI"),
        ("UPI/987654321012/ravi.kumar@okbank/RAVI KUMAR", "RAVI.KUMAR"),
        ("123456789012", None),
    ],
)
def test_counterparty_key(narration, key):
    assert counterparty_key(narration) == key


def test_rule_tags():
    assert rule_tags("NACH RTN CHG FOR EMI") == [
        "BOUNCE_PATTERN",
        "BOUNCE_CHARGE",
        "NACH_ECS",
        "LOAN_HINT",
    ]
    assert rule_tags("CASH DEP BY SELF AT BRANCH") == ["CASH", "SELF_HINT"]
    assert rule_tags("IMPS/SALARY PAYROLL NOV") == ["IMPS", "SALARY_HINT"]
    assert rule_tags("REACHED") == []  # 'ACH' only as a word


def test_header_metadata():
    meta = parse_header(
        "Sample Co-operative Bank — STATEMENT OF ACCOUNT\n"
        "Account Holder: Sample Traders | A/C No: 900083449536 | IFSC: SYNB0001042\n"
        "Statement Period: 01-Oct-2025 to 30-Sep-2026\n"
        "Opening Balance: Rs. 3,53,000.00 Cr | Closing Balance: 1,000.00 Dr"
    )
    assert meta["bank_name"] == "Sample Co-operative Bank"
    assert meta["account_holder"] == "Sample Traders"
    assert meta["account_number_masked"] == "XXXX9536"
    assert meta["ifsc"] == "SYNB0001042"
    assert (meta["period_start"], meta["period_end"]) == ("2025-10-01", "2026-09-30")
    assert (meta["opening_balance"], meta["closing_balance"]) == ("353000.00", "-1000.00")


# --- hand-built statements -----------------------------------------------------------------


def _statement_pdf(
    path: Path,
    header: list[str],
    rows: list[list[str]],
    *,
    opening: str = "1,000.00",
    closing: str | None = None,
    ruled: bool = True,
) -> Path:
    styles = getSampleStyleSheet()
    story = [
        Paragraph("Test Bank — STATEMENT OF ACCOUNT", styles["Heading2"]),
        Paragraph(
            f"Account Holder: Test Co | A/C No: 900011112222 | IFSC: TEST0001234<br/>"
            f"Statement Period: 01/01/2026 to 31/01/2026<br/>"
            f"Opening Balance: {opening} | Closing Balance: {closing or '0.00'}",
            styles["Normal"],
        ),
    ]
    table = Table([header, *rows])
    style = [("FONTSIZE", (0, 0), (-1, -1), 8)]
    if ruled:
        style.append(("GRID", (0, 0), (-1, -1), 0.4, colors.grey))
    table.setStyle(TableStyle(style))
    story.append(table)
    SimpleDocTemplate(str(path), pagesize=A4).build(story)
    return path


def _extract(path: Path, llm=None) -> ExtractionResult:
    with pdfplumber.open(path) as pdf:
        n, first = len(pdf.pages), pdf.pages[0].extract_text(layout=True)
    return extract_bank_statement(path, [(i, i) for i in range(1, n + 1)], first, llm=llm)


DC_HEADER = ["Date", "Narration", "Debit", "Credit", "Balance"]
DC_ROWS = [
    ["02/01/2026", "NEFT/CR/BUYER ONE", "", "500.00", "1,500.00"],
    ["03/01/2026", "NEFT/DR/SUPPLIER", "200.00", "", "1,300.00"],
    ["04/01/2026", "UPI/CR/BUYER TWO", "", "50.25", "1,350.25"],
]


def test_simple_statement_extracts_and_balances(tmp_path):
    r = _extract(_statement_pdf(tmp_path / "a.pdf", DC_HEADER, DC_ROWS, closing="1,350.25"))
    assert r.status == ExtractionStatus.EXTRACTED and r.issues == []
    assert [(x.direction, x.amount, x.balance) for x in r.rows] == [
        (TxnDirection.CREDIT, Decimal("500.00"), Decimal("1500.00")),
        (TxnDirection.DEBIT, Decimal("200.00"), Decimal("1300.00")),
        (TxnDirection.CREDIT, Decimal("50.25"), Decimal("1350.25")),
    ]
    assert [x.row_index for x in r.rows] == [1, 2, 3]
    assert r.summary["balance_ok_ratio"] == "1.000000"


def test_unruled_statement_uses_the_word_reader(tmp_path):
    r = _extract(_statement_pdf(tmp_path / "u.pdf", DC_HEADER, DC_ROWS, ruled=False))
    assert r.status == ExtractionStatus.EXTRACTED and len(r.rows) == 3


def test_newest_first_statement_is_validated_in_reverse(tmp_path):
    rows = list(reversed(DC_ROWS))
    r = _extract(_statement_pdf(tmp_path / "n.pdf", DC_HEADER, rows))
    assert r.summary["newest_first"] is True and r.status == ExtractionStatus.EXTRACTED
    assert [x.txn_date.day for x in r.rows] == [2, 3, 4]  # stored chronologically


def test_swapped_debit_credit_columns_are_detected(tmp_path):
    # Headers say Debit/Credit but the bank printed them the other way round.
    header = ["Date", "Narration", "Credit", "Debit", "Balance"]
    r = _extract(_statement_pdf(tmp_path / "s.pdf", header, DC_ROWS))
    assert r.summary["direction_swapped"] is True
    assert r.rows[0].direction == TxnDirection.CREDIT  # money in, by the balances
    assert r.status == ExtractionStatus.EXTRACTED


def test_closing_balance_mismatch_is_an_issue(tmp_path):
    r = _extract(_statement_pdf(tmp_path / "c.pdf", DC_HEADER, DC_ROWS, closing="9,999.00"))
    assert [i.code for i in r.issues] == ["CLOSING_BALANCE_MISMATCH"]


def test_wrong_balances_lower_the_status(tmp_path):
    rows = [r[:] for r in DC_ROWS]
    rows[1][4] = "1,301.00"  # off by one rupee → this row and the next fail
    r = _extract(_statement_pdf(tmp_path / "w.pdf", DC_HEADER, rows))
    assert r.summary["rows_balance_failed"] == 2
    assert r.status == ExtractionStatus.FAILED  # 1/3 ok < 0.90
    assert "BALANCE_CHECK_FAILED" in [i.code for i in r.issues]


def test_no_balance_column_is_partial(tmp_path):
    header = ["Date", "Narration", "Debit", "Credit"]
    r = _extract(_statement_pdf(tmp_path / "p.pdf", header, [row[:4] for row in DC_ROWS]))
    assert r.status == ExtractionStatus.PARTIAL and r.summary["balance_ok_ratio"] is None
    assert all(x.balance_check_ok is None for x in r.rows)


def test_row_with_both_debit_and_credit_is_ambiguous(tmp_path):
    rows = [r[:] for r in DC_ROWS]
    rows[1][3] = "5.00"
    r = _extract(_statement_pdf(tmp_path / "b.pdf", DC_HEADER, rows))
    assert len(r.rows) == 2 and "ROW_AMBIGUOUS_AMOUNT" in [i.code for i in r.issues]


def test_amount_and_drcr_layout(tmp_path):
    header = ["Date", "Description", "Amount", "Dr/Cr", "Balance"]
    rows = [
        ["02/01/2026", "NEFT/CR/BUYER", "500.00", "Cr", "1,500.00"],
        ["03/01/2026", "NEFT/DR/SUPPLIER", "200.00", "Dr", "1,300.00"],
    ]
    r = _extract(_statement_pdf(tmp_path / "d.pdf", header, rows))
    assert [x.direction for x in r.rows] == [TxnDirection.CREDIT, TxnDirection.DEBIT]
    assert r.status == ExtractionStatus.EXTRACTED


class FakeMapper:
    def __init__(self):
        self.messages: list[str] = []

    def with_structured_output(self, schema):
        return self

    def invoke(self, messages, config=None):
        from app.extractors.bank_statement import ColumnMapping

        self.messages.append(messages[1][1])
        fields = ["date", "narration", "debit", "credit", "balance"]
        return ColumnMapping.model_validate(
            {"columns": [{"column_index": i, "field": f} for i, f in enumerate(fields)]}
        )


def test_unknown_headers_go_to_the_llm_mapper_without_digits(tmp_path):
    header = ["Col A", "Col B", "Col C", "Col D", "Col E"]
    path = _statement_pdf(tmp_path / "l.pdf", header, DC_ROWS)
    mapper = FakeMapper()
    r = _extract(path, llm=mapper)
    assert r.summary["mapping_method"] == "LLM" and r.status == ExtractionStatus.EXTRACTED
    assert len(mapper.messages) == 1  # one call per distinct header, not per page
    sample_rows = [
        line.split(":", 1)[1] for line in mapper.messages[0].splitlines() if line.startswith("row ")
    ]
    assert len(sample_rows) == 3
    assert not any(ch.isdigit() for row in sample_rows for ch in row)  # amounts never sent
    assert mask_digits("1,500.00") == "#,###.##"


@pytest.mark.parametrize("ruled", [True, False])
def test_unknown_headers_without_llm_fail_with_an_issue(tmp_path, ruled):
    header = ["Col A", "Col B", "Col C", "Col D", "Col E"]
    r = _extract(_statement_pdf(tmp_path / "x.pdf", header, DC_ROWS, ruled=ruled))
    assert r.status == ExtractionStatus.FAILED and r.rows == []
    assert [i.code for i in r.issues] == ["LLM_MAPPING_UNAVAILABLE"]


def test_llm_mapper_also_works_for_unruled_tables(tmp_path):
    header = ["Col A", "Col B", "Col C", "Col D", "Col E"]
    r = _extract(_statement_pdf(tmp_path / "y.pdf", header, DC_ROWS, ruled=False), FakeMapper())
    assert r.summary["mapping_method"] == "LLM" and r.status == ExtractionStatus.EXTRACTED


# --- overlap de-duplication ----------------------------------------------------------------


def _row(i, day, amount, balance):
    return BankRow(i, 1, date(2026, 1, day), None, "X", None, TxnDirection.CREDIT,
                   Decimal(amount), Decimal(balance))


def _result(rows, account="XXXX2222"):
    return ExtractionResult(
        ExtractionStatus.EXTRACTED,
        {"account_number_masked": account, "duplicates_removed": 0, "rows_total": len(rows)},
        rows,
        [],
    )


def test_overlapping_statements_of_one_account_are_deduplicated_and_gaps_flagged():
    a = _result([_row(1, 1, "10", "110"), _row(2, 2, "10", "120")])
    b = _result([_row(1, 2, "10", "120"), _row(2, 3, "5", "125")])  # first row overlaps
    c = _result([_row(1, 20, "1", "126")])  # 17 days after b ends
    other = _result([_row(1, 2, "10", "120")], account="XXXX9999")  # different account
    dedupe_statements([("a", a), ("b", b), ("c", c), ("o", other)])
    assert [r.txn_date.day for r in b.rows] == [3] and b.rows[0].row_index == 1
    assert b.summary["duplicates_removed"] == 1 and b.summary["rows_total"] == 1
    assert [i.code for i in c.issues] == ["PERIOD_GAP"]
    assert len(other.rows) == 1 and other.summary["duplicates_removed"] == 0


# --- every synthetic layout against ground truth ---------------------------------------------


@pytest.fixture(scope="module")
def layouts(tmp_path_factory) -> Path:
    from synth.generate import generate_dataset

    return generate_dataset(
        seed=31,
        count=6,
        name="layouts",
        layouts_arg="L1,L2,L3,L4,L5,L6",
        out_dir=tmp_path_factory.mktemp("lay"),
    )


def test_every_layout_matches_ground_truth_exactly(layouts):
    """Dev layouts L1–L4 and held-out L5/L6 (SC-3 target: >= 98% balance-ok rows)."""
    seen = set()
    for files in sorted(layouts.glob("case_*_files")):
        truth = json.loads((layouts / f"{files.name[:-6]}.ground_truth.json").read_text())
        pdf_path = files / "bank_statement.pdf"
        if not pdf_path.exists():  # MISSING_DOCUMENT persona
            continue
        r = _extract(pdf_path)
        want = [
            (t["txn_date"], t["direction"], t["amount"], t["balance"], t["narration"])
            for t in truth["transactions"]
        ]
        got = [
            (x.txn_date.isoformat(), str(x.direction), f"{x.amount:.2f}", f"{x.balance:.2f}",
             x.narration)
            for x in r.rows
        ]
        assert got == want, truth["layout"]
        assert r.status == ExtractionStatus.EXTRACTED and r.issues == [], truth["layout"]
        seen.add(truth["layout"])
    assert len(seen) >= 5


def test_ruled_table_reader_is_a_working_fallback(tmp_path, monkeypatch):
    """The word reader is tried first (much cheaper); the ruled detector must still work when
    the word reader cannot anchor a page."""
    import app.extractors.bank_statement as bank

    monkeypatch.setattr(bank, "read_word_table", lambda *a, **k: None)
    r = _extract(_statement_pdf(tmp_path / "r.pdf", DC_HEADER, DC_ROWS, closing="1,350.25"))
    assert r.status == ExtractionStatus.EXTRACTED and len(r.rows) == 3 and r.issues == []


def test_repeated_row_issues_are_capped_with_a_total():
    from app.extractors.bank_statement import MAX_ISSUES_PER_CODE, cap_repeated_issues
    from app.extractors.common import ExtractionIssue

    many = [ExtractionIssue(code="ROW_AMBIGUOUS_AMOUNT", page_number=p % 7 + 1, message="x")
            for p in range(500)]
    capped = cap_repeated_issues([*many, ExtractionIssue(code="PERIOD_GAP", message="gap")])
    ambiguous = [i for i in capped if i.code == "ROW_AMBIGUOUS_AMOUNT"]
    assert len(ambiguous) == MAX_ISSUES_PER_CODE + 1
    assert "500 occurrences" in ambiguous[-1].message
    assert "[1, 2, 3, 4, 5, 6, 7]" in ambiguous[-1].message
    assert [i.code for i in capped].count("PERIOD_GAP") == 1


def test_a_statement_fully_contained_in_another_becomes_skipped():
    a = _result([_row(1, 1, "10", "110"), _row(2, 2, "10", "120")])
    copy = _result([_row(1, 1, "10", "110"), _row(2, 2, "10", "120")])
    for r in (*a.rows, *copy.rows):
        r.balance_check_ok = True
    dedupe_statements([("a", a), ("copy", copy)])
    assert len(a.rows) == 2 and a.status == ExtractionStatus.EXTRACTED
    assert copy.rows == [] and copy.status == ExtractionStatus.SKIPPED
    assert copy.summary["reason"] == "duplicate_statement"
    assert (copy.summary["rows_total"], copy.summary["balance_ok_ratio"]) == (0, None)
    assert copy.summary["duplicates_removed"] == 2


@pytest.mark.parametrize(
    "narration",
    ["ECS/NACH RETURN CHARGES + GST", "BOUNCE CHARGES", "CHQ RTN CHGS 12", "NACH RTN CHG",
     "CHEQUE RETURN CHARGE", "DISHONOUR CHGS"],
)
def test_spelled_out_return_charges_are_bounce_charges(narration):
    assert "BOUNCE_CHARGE" in rule_tags(narration)


def test_a_return_itself_is_not_a_charge():
    assert "BOUNCE_CHARGE" not in rule_tags("CHQ/NACH RETURN INSUFFICIENT FUNDS")
