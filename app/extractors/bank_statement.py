"""
app/extractors/bank_statement.py
--------------------------------
Format-agnostic bank statement extractor (M06 §3, D-008). Deterministic code reads every value;
the LLM may only map unknown column headers, and it never sees a digit (R-09).

The running-balance check is the self-test that makes unknown layouts trustworthy: each row's
printed balance must equal the previous balance + credit − debit (±0.01).
"""

import logging
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pdfplumber
from pydantic import BaseModel, ConfigDict

from app.domain.enums import ExtractionStatus, TxnDirection
from app.extractors.bank_tables import (
    STANDARD_FIELDS,
    ColumnGeometry,
    RawTable,
    format_fingerprint,
    is_header_row,
    map_header,
    mapping_complete,
    read_pipe_table,
    read_ruled_table,
    read_word_table,
    read_word_table_from_words,
)
from app.extractors.common import (
    IFSC_RE,
    ExtractionIssue,
    mask_account,
    normalise_text,
    parse_amount,
    parse_amount_detail,
    parse_date,
)

logger = logging.getLogger(__name__)

VERSION = "bank-1.0.0"
BALANCE_TOLERANCE = Decimal("0.01")
# A line without a date is wrapped narration only if it sits this close (points) under the
# previous line; anything further away (footers, notes) is not part of the row.
CONTINUATION_MAX_GAP = 4.0
_RATIO_Q = Decimal("0.000001")


# --- results -------------------------------------------------------------------------------


@dataclass
class BankRow:
    row_index: int  # 1-based, chronological order within the document
    page_number: int
    txn_date: date
    value_date: date | None
    narration: str
    reference: str | None
    direction: TxnDirection
    amount: Decimal
    balance: Decimal | None
    balance_check_ok: bool | None = None
    counterparty_key: str | None = None
    rule_tags: list[str] = field(default_factory=list)


@dataclass
class ExtractionResult:
    status: ExtractionStatus
    summary: dict[str, Any]
    rows: list[BankRow]
    issues: list[ExtractionIssue]


# --- header metadata (first page) ----------------------------------------------------------

_HOLDER_RE = re.compile(
    r"account\s+holder(?:'s)?(?:\s+name)?\s*[:\-]\s*(.+?)\s*(?:\||$)", re.I | re.M
)
_ACCOUNT_RE = re.compile(
    r"\b(?:a/c|account)\s*(?:no|number)\.?\s*[:\-]?\s*([0-9xX*][0-9xX*\s-]{3,30}[0-9])", re.I
)
_PERIOD_RE = re.compile(
    r"(?:statement\s+)?period\s*(?:from)?\s*[:\-]?\s*(.+?)\s+to\s+(.+?)\s*(?:\||$)", re.I | re.M
)
_OPENING_RE = re.compile(r"opening\s+balance\s*[:\-]?\s*([^|\n]+)", re.I)
_CLOSING_RE = re.compile(r"closing\s+balance\s*[:\-]?\s*([^|\n]+)", re.I)
_TITLE_RE = re.compile(r"^\s*(.+?)\s*[\-–—:|�]*\s*statement\s+of\s+account", re.I | re.M)


def _amount_in(rx: re.Pattern[str], text: str) -> Decimal | None:
    m = rx.search(text)
    if not m:
        return None
    # The value is the first amount-looking token (labels may be followed by other text).
    token = re.search(
        r"(?:₹|rs\.?|inr)?\s*-?\(?\d[\d,]*(?:\.\d+)?\)?\s*(?:cr|dr)?", m.group(1), re.I
    )
    return parse_amount(token.group(0)) if token else None


def _leading_date(text: str) -> date | None:
    """The date at the start of `text`, which may run on into other header fields when a
    vision transcription merges header lines ("30/09/2026 Opening Balance: 3,44,000.00")."""
    tokens = text.split()
    for n in (1, 2, 3):  # "30/09/2026", "30 Sep" (never alone), "30 Sep 2026"
        parsed = parse_date(" ".join(tokens[:n]))
        if parsed is not None:
            return parsed
    return None


def parse_header(text: str) -> dict[str, Any]:
    """Statement metadata from the first page text (regex based)."""
    flat = "\n".join(normalise_text(line) for line in text.splitlines() if line.strip())
    meta: dict[str, Any] = {
        "bank_name": None,
        "account_holder": None,
        "account_number_masked": None,
        "ifsc": None,
        "period_start": None,
        "period_end": None,
        "opening_balance": None,
        "closing_balance": None,
        "currency": "INR",
    }
    if m := _TITLE_RE.search(flat):
        name = m.group(1).strip(" -–—:|�")
        meta["bank_name"] = name[:200] or None
    if m := _HOLDER_RE.search(flat):
        meta["account_holder"] = m.group(1).strip()[:300] or None
    if m := _ACCOUNT_RE.search(flat):
        meta["account_number_masked"] = mask_account(m.group(1))
    if m := IFSC_RE.search(flat):
        meta["ifsc"] = m.group(0)
    if m := _PERIOD_RE.search(flat):
        start, end = _leading_date(m.group(1)), _leading_date(m.group(2))
        meta["period_start"] = start.isoformat() if start else None
        meta["period_end"] = end.isoformat() if end else None
    opening, closing = _amount_in(_OPENING_RE, flat), _amount_in(_CLOSING_RE, flat)
    meta["opening_balance"] = str(opening) if opening is not None else None
    meta["closing_balance"] = str(closing) if closing is not None else None
    return meta


# --- derived fields ------------------------------------------------------------------------

_RAIL_RE = re.compile(
    r"^(?:NEFT|RTGS|IMPS|UPI|ACH|NACH|ECS|TRF|BY\s+TRANSFER|TO\s+TRANSFER|CR|DR)\b[\s:/\-]*"
)
_LONG_REF_RE = re.compile(r"\b[A-Z]*\d{6,}[A-Z0-9]*\b")


def counterparty_key(narration: str) -> str | None:
    """Normalised counterparty name from the narration (M06 §3.1 step 9)."""
    s = re.sub(r"@[A-Z0-9.\-]+", "", narration.upper())  # UPI handle domain
    for segment in re.split(r"[/|]", s):
        seg = segment.strip()
        while True:
            stripped = _RAIL_RE.sub("", seg).strip()
            if stripped == seg:
                break
            seg = stripped
        seg = " ".join(_LONG_REF_RE.sub(" ", seg).split()).strip(" -:")
        if len(re.sub(r"[^A-Z]", "", seg)) >= 2:
            return seg[:60]
    return None


RULE_TAGS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (name, re.compile(pattern))
    for name, pattern in (
        (
            "BOUNCE_PATTERN",
            r"RETURN|\bRTN\b|\bRETD\b|REVERSAL OF|INSUFF|CHQ RET|ECS RET|NACH RTN|BOUNCE"
            r"|DISHONOU?R",
        ),
        # Any return/bounce word followed by a charge word ("RETURN CHARGES", "RTN CHGS",
        # "BOUNCE CHG"...). Spelled-out "CHARGES" was missed before, so charges were counted
        # as bounces (M08 bounce_count).
        (
            "BOUNCE_CHARGE",
            r"\b(?:RETURN|RTN|RETD|BOUNCE|DISHONOU?R)\w*\s+(?:CHG|CHGS|CHRG|CHARGE|CHARGES)\b",
        ),
        ("NACH_ECS", r"\bN?ACH\b|NACH|\bECS\b"),
        ("CASH", r"CASH DEP|CASH DEPOSIT|BY CASH|CASH WDL|ATM WDL|\bATW\b"),
        ("UPI", r"\bUPI\b"),
        ("NEFT", r"\bNEFT\b"),
        ("RTGS", r"\bRTGS\b"),
        ("IMPS", r"\bIMPS\b"),
        ("CHEQUE", r"\bCHQ\b|\bCLG\b|CLEARING"),
        ("INTEREST", r"\bINT\.? ?PD\b|INTEREST CREDIT|\bINT CR\b"),
        ("SELF_HINT", r"\bSELF\b|OWN A/C|OWN ACCOUNT|SWEEP"),
        ("LOAN_HINT", r"LOAN|\bDISB|DISBURSAL|\bEMI\b|FINSERV|FINANCE|CAPITAL"),
        ("TAX_HINT", r"\bGST\b|\bTDS\b|CBDT|\bTAX\b"),
        ("SALARY_HINT", r"SALARY|\bSAL\b|PAYROLL"),
    )
)


def rule_tags(narration: str) -> list[str]:
    upper = narration.upper()
    return [name for name, rx in RULE_TAGS if rx.search(upper)]


# --- LLM column mapper (headers only, digits masked) -----------------------------------------


class _ColumnAssignment(BaseModel):
    model_config = ConfigDict(extra="forbid")

    column_index: int
    field: str


class ColumnMapping(BaseModel):
    model_config = ConfigDict(extra="forbid")

    columns: list[_ColumnAssignment]


def mask_digits(text: str) -> str:
    return re.sub(r"\d", "#", text)


def llm_map_columns(
    header: list[str], samples: list[list[str]], llm: Any | None
) -> dict[int, str] | None:
    """Ask the LLM to map columns. It sees the header and digit-masked sample rows only."""
    if llm is None:
        return None
    from app.prompts.column_mapper import SYSTEM_PROMPT, build_user_message
    from app.services.llm import llm_retry
    from app.services.llm_usage import llm_call_config

    message = build_user_message(header, [[mask_digits(c) for c in row] for row in samples])
    try:
        result = llm_retry(llm.with_structured_output(ColumnMapping).invoke)(
            [("system", SYSTEM_PROMPT), ("human", message)],
            config=llm_call_config("column_mapper"),
        )
        if isinstance(result, dict):
            result = ColumnMapping.model_validate(result)
    except Exception as exc:
        logger.warning("Column mapper LLM failed: %s", type(exc).__name__)
        return None
    mapping: dict[int, str] = {}
    for item in result.columns:
        fld = item.field.strip().lower()
        if fld == "ignore" or fld not in STANDARD_FIELDS:
            continue
        if 0 <= item.column_index < len(header) and fld not in mapping.values():
            mapping[item.column_index] = fld
    return mapping if mapping_complete(mapping) else None


# --- row assembly and parsing --------------------------------------------------------------


@dataclass
class _Draft:
    page_number: int
    cells: dict[str, str]


def _cell(cells: list[str], mapping: dict[int, str], name: str) -> str:
    for i, fld in mapping.items():
        if fld == name and i < len(cells):
            return cells[i]
    return ""


def _assemble(
    table: RawTable, mapping: dict[int, str], issues: list[ExtractionIssue]
) -> list[_Draft]:
    """A row starts where the date column parses; other lines are wrapped narration."""
    drafts: list[_Draft] = []
    amount_fields = ("debit", "credit", "amount", "balance")
    for raw in table.rows:
        if is_header_row(raw.cells):  # repeated header
            continue
        named = {fld: _cell(raw.cells, mapping, fld) for fld in set(mapping.values())}
        if parse_date(named.get("date")):
            drafts.append(_Draft(table.page_number, named))
            continue
        has_amount = any(parse_amount(named.get(f)) is not None for f in amount_fields)
        if named.get("date") and has_amount:
            issues.append(
                ExtractionIssue(
                    code="ROW_UNPARSEABLE_DATE",
                    page_number=table.page_number,
                    message=f"Row with amounts has an unreadable date: {named['date'][:30]!r}",
                )
            )
            continue
        if not drafts or has_amount:
            continue  # text before the first row (e.g. "B/F") or an undated amount line
        if raw.gap_before is not None and raw.gap_before > CONTINUATION_MAX_GAP:
            continue  # footer / note under the table
        extra = " ".join(v for f, v in named.items() if v and f in ("narration", "reference"))
        others = [v for f, v in named.items() if v and f not in ("narration", "reference")]
        if extra and not others:
            last = drafts[-1].cells
            last["narration"] = f"{last.get('narration', '')} {extra}".strip()
    return drafts


_DRCR = {
    "cr": "CREDIT",
    "c": "CREDIT",
    "credit": "CREDIT",
    "dr": "DEBIT",
    "d": "DEBIT",
    "debit": "DEBIT",
}


def _parse_row(draft: _Draft, issues: list[ExtractionIssue]) -> BankRow | None:
    c = draft.cells
    direction: str | None = None
    amount: Decimal | None = None
    if "debit" in c or "credit" in c:
        debit, credit = parse_amount_detail(c.get("debit")), parse_amount_detail(c.get("credit"))
        debit_v = abs(debit.value) if debit and debit.value != 0 else None
        credit_v = abs(credit.value) if credit and credit.value != 0 else None
        if (debit_v is None) != (credit_v is None):
            direction, amount = ("DEBIT", debit_v) if debit_v is not None else ("CREDIT", credit_v)
    else:
        parsed = parse_amount_detail(c.get("amount"))
        marker = _DRCR.get(normalise_text(c.get("dr_cr", "")).lower().rstrip("."))
        if marker is None and parsed is not None and parsed.marker:
            marker = "DEBIT" if parsed.marker == "DR" else "CREDIT"
        if parsed is not None and parsed.value != 0 and marker:
            direction, amount = marker, abs(parsed.value)
    if direction is None or amount is None:
        issues.append(
            ExtractionIssue(
                code="ROW_AMBIGUOUS_AMOUNT",
                page_number=draft.page_number,
                message="Row has no single readable debit/credit amount.",
            )
        )
        return None
    reference = normalise_text(c.get("reference", "")) or None
    return BankRow(
        row_index=0,
        page_number=draft.page_number,
        txn_date=parse_date(c["date"]),  # type: ignore[arg-type]  # checked in _assemble
        value_date=parse_date(c.get("value_date")),
        narration=normalise_text(c.get("narration", "")),
        reference=reference[:100] if reference else None,
        direction=TxnDirection(direction),
        amount=amount,
        balance=parse_amount(c.get("balance")),
    )


# --- running-balance validation ------------------------------------------------------------


def _check(rows: list[BankRow], opening: Decimal | None, flipped: bool) -> list[bool | None]:
    results: list[bool | None] = []
    previous = opening
    for row in rows:
        if row.balance is None or previous is None:
            results.append(None)
        else:
            credit = row.direction == TxnDirection.CREDIT
            if flipped:
                credit = not credit
            expected = previous + (row.amount if credit else -row.amount)
            results.append(abs(expected - row.balance) <= BALANCE_TOLERANCE)
        previous = row.balance
    return results


def _is_newest_first(rows: list[BankRow]) -> bool:
    if len(rows) < 2:
        return False
    dates = [r.txn_date for r in rows]
    if dates[0] <= dates[-1]:
        return False
    descending = sum(1 for a, b in zip(dates, dates[1:], strict=False) if a >= b)
    return descending >= 0.9 * (len(dates) - 1)


def _status(
    rows: list[BankRow], ratio: Decimal | None, ok_min: Decimal, partial_min: Decimal
) -> ExtractionStatus:
    if not rows:
        return ExtractionStatus.FAILED
    if ratio is None:
        return ExtractionStatus.PARTIAL  # not checkable (no balance column)
    if ratio >= ok_min:
        return ExtractionStatus.EXTRACTED
    if ratio >= partial_min:
        return ExtractionStatus.PARTIAL
    return ExtractionStatus.FAILED


MAX_ISSUES_PER_CODE = 20


def cap_repeated_issues(issues: list[ExtractionIssue]) -> list[ExtractionIssue]:
    """Per-row issues (e.g. ROW_AMBIGUOUS_AMOUNT) can repeat thousands of times on a badly
    read statement. Keep the first MAX_ISSUES_PER_CODE of each code and add one issue with the
    total count and affected pages, so `extraction_summary` stays small but loses no signal."""
    by_code: dict[str, list[ExtractionIssue]] = defaultdict(list)
    for issue in issues:
        by_code[issue.code].append(issue)
    capped: list[ExtractionIssue] = []
    for code, items in by_code.items():
        capped.extend(items[:MAX_ISSUES_PER_CODE])
        if len(items) > MAX_ISSUES_PER_CODE:
            pages = sorted({i.page_number for i in items if i.page_number is not None})
            capped.append(
                ExtractionIssue(
                    code=code,
                    page_number=pages[0] if pages else None,
                    message=f"{len(items)} occurrences in total on page(s) {pages}; "
                    f"only the first {MAX_ISSUES_PER_CODE} are listed.",
                )
            )
    return capped


# --- entry point ---------------------------------------------------------------------------


def extract_bank_statement(
    pdf_path: Path,
    pages: list[tuple[int, int]],
    first_page_text: str,
    *,
    llm: Any | None = None,
    balance_ok_min: Decimal = Decimal("0.98"),
    balance_ok_partial_min: Decimal = Decimal("0.90"),
    page_words: dict[int, Any] | None = None,
    page_texts: dict[int, str] | None = None,
    vision_pages: set[int] | None = None,
) -> ExtractionResult:
    """Extract one bank statement document.

    `pages` = (submission page_number, 1-based page_in_file) for every page of the document.
    `page_words` = word boxes per submission page from the page reader, if available.
    `page_texts` / `vision_pages` = transcribed pipe tables for LLM_VISION / image pages.
    """
    issues: list[ExtractionIssue] = []
    meta = parse_header(first_page_text)
    mapping: dict[int, str] | None = None
    header: list[str] | None = None
    mapping_method = "RULE"
    geometry: ColumnGeometry | None = None
    tried_llm_for: set[str] = set()
    drafts: list[_Draft] = []

    page_words = page_words or {}
    page_texts = page_texts or {}
    vision_set = set(vision_pages or ())
    is_image_file = pdf_path.suffix.lower() in {".jpg", ".jpeg", ".png"}
    pdf: Any = None

    def pdf_page(page_in_file: int) -> Any:
        nonlocal pdf
        if pdf is None:
            pdf = pdfplumber.open(str(pdf_path))
        return pdf.pages[page_in_file - 1]

    try:
        for page_number, page_in_file in pages:
            # Vision-transcribed or image pages produce pipe tables in page_texts.
            # Otherwise word positions first, ruled table detector second.
            if page_number in vision_set or is_image_file:
                table = read_pipe_table(
                    page_texts.get(page_number, ""),
                    page_number,
                    len(header) if header else None,
                )
            elif page_words.get(page_number):
                table = read_word_table_from_words(
                    list(page_words[page_number]), page_number, geometry
                )
            else:
                table = read_word_table(pdf_page(page_in_file), page_number, geometry)
            if (
                (table is None or not table.rows)
                and page_number not in vision_set
                and not is_image_file
            ):
                ruled = read_ruled_table(
                    pdf_page(page_in_file), page_number, len(header) if header else None
                )
                table = ruled or table
            if table is None:
                issues.append(
                    ExtractionIssue(
                        code="NO_TABLE_FOUND",
                        page_number=page_number,
                        message="No transaction table found on this page.",
                    )
                )
                continue
            if table.geometry is not None:
                geometry = table.geometry
            if table.header is not None:
                page_mapping = map_header(table.header)
                if not mapping_complete(page_mapping):
                    fingerprint = format_fingerprint(table.header)
                    llm_mapping = None
                    if fingerprint not in tried_llm_for:
                        tried_llm_for.add(fingerprint)
                        samples = [r.cells for r in table.rows[:3]]
                        llm_mapping = llm_map_columns(table.header, samples, llm)
                        if llm_mapping is None:
                            issues.append(
                                ExtractionIssue(
                                    code="LLM_MAPPING_UNAVAILABLE"
                                    if llm is None
                                    else "MAPPING_INCOMPLETE",
                                    page_number=page_number,
                                    message="Required columns could not be identified: "
                                    + " | ".join(table.header),
                                )
                            )
                    if llm_mapping is None:
                        continue
                    page_mapping, mapping_method = llm_mapping, "LLM"
                mapping, header = page_mapping, table.header
            elif mapping is None:
                issues.append(
                    ExtractionIssue(
                        code="HEADER_NOT_FOUND",
                        page_number=page_number,
                        message="Table has no header row and no earlier page to reuse.",
                    )
                )
                continue
            drafts.extend(_assemble(table, mapping, issues))
    finally:
        if pdf is not None:
            pdf.close()

    printed = [r for r in (_parse_row(d, issues) for d in drafts) if r is not None]
    newest_first = _is_newest_first(printed)
    rows = list(reversed(printed)) if newest_first else printed

    opening = Decimal(meta["opening_balance"]) if meta["opening_balance"] else None
    as_is, flipped = _check(rows, opening, False), _check(rows, opening, True)
    swapped = sum(1 for x in flipped if x) > sum(1 for x in as_is if x)
    if swapped:
        logger.warning("Debit/credit look swapped for %s; using the swapped reading.", pdf_path)
        for row in rows:
            row.direction = (
                TxnDirection.DEBIT if row.direction == TxnDirection.CREDIT else TxnDirection.CREDIT
            )
    checks = flipped if swapped else as_is
    failed_pages: set[int] = set()
    for i, (row, ok) in enumerate(zip(rows, checks, strict=True), start=1):
        row.row_index = i
        row.balance_check_ok = ok
        row.counterparty_key = counterparty_key(row.narration)
        row.rule_tags = rule_tags(row.narration)
        if ok is False:
            failed_pages.add(row.page_number)

    checked = [ok for ok in checks if ok is not None]
    rows_ok = sum(1 for ok in checked if ok)
    ratio = (Decimal(rows_ok) / Decimal(len(checked))).quantize(_RATIO_Q) if checked else None
    if failed_pages:
        issues.append(
            ExtractionIssue(
                code="BALANCE_CHECK_FAILED",
                page_number=min(failed_pages),
                message=f"{len(checked) - rows_ok} row(s) fail the running-balance check on "
                f"page(s) {sorted(failed_pages)}.",
            )
        )
    closing = Decimal(meta["closing_balance"]) if meta["closing_balance"] else None
    if closing is not None and rows and rows[-1].balance is not None:
        if abs(rows[-1].balance - closing) > BALANCE_TOLERANCE:
            issues.append(
                ExtractionIssue(
                    code="CLOSING_BALANCE_MISMATCH",
                    page_number=rows[-1].page_number,
                    message=f"Last row balance {rows[-1].balance} != printed closing {closing}.",
                )
            )

    issues = cap_repeated_issues(issues)
    summary = {
        **meta,
        "rows_total": len(rows),
        "rows_balance_ok": rows_ok,
        "rows_balance_failed": len(checked) - rows_ok,
        "balance_ok_ratio": str(ratio) if ratio is not None else None,
        "newest_first": newest_first,
        "direction_swapped": swapped,
        "mapping_method": mapping_method,
        "format_fingerprint": format_fingerprint(header) if header else None,
        "duplicates_removed": 0,
    }
    status = _status(rows, ratio, balance_ok_min, balance_ok_partial_min)
    return ExtractionResult(status, summary, rows, issues)


# --- several statements of the same account (M06 §3.1 step 10) ------------------------------


def _recount(result: ExtractionResult, removed: int) -> None:
    """Balance stats describe the rows that are kept. A statement whose rows ALL appear in an
    earlier statement of the same account is a duplicate: SKIPPED, not "EXTRACTED with 0 rows"
    (which would read as a perfect, empty statement)."""
    checked = [r.balance_check_ok for r in result.rows if r.balance_check_ok is not None]
    ok = sum(1 for c in checked if c)
    result.summary.update(
        duplicates_removed=removed,
        rows_total=len(result.rows),
        rows_balance_ok=ok,
        rows_balance_failed=len(checked) - ok,
        balance_ok_ratio=str((Decimal(ok) / Decimal(len(checked))).quantize(_RATIO_Q))
        if checked
        else None,
    )
    if not result.rows:
        result.status = ExtractionStatus.SKIPPED
        result.summary["reason"] = "duplicate_statement"


def dedupe_statements(results: list[tuple[Any, ExtractionResult]]) -> None:
    """Across statements of the same masked account: drop rows already seen (same date, amount,
    direction, balance) from later statements, and flag gaps > 3 days between periods.
    Modifies the results in place. `results` = (document key, result) in document order."""
    by_account: dict[str, list[ExtractionResult]] = defaultdict(list)
    for _, result in results:
        account = result.summary.get("account_number_masked")
        if account and result.rows:
            by_account[account].append(result)
    for statements in by_account.values():
        if len(statements) < 2:
            continue
        statements.sort(key=lambda r: r.rows[0].txn_date)
        seen: set[tuple[Any, ...]] = set()
        for index, result in enumerate(statements):
            kept: list[BankRow] = []
            for row in result.rows:
                key = (row.txn_date, row.amount, row.direction, row.balance)
                if key in seen:
                    continue
                seen.add(key)
                kept.append(row)
            removed = len(result.rows) - len(kept)
            if removed:
                for i, row in enumerate(kept, start=1):
                    row.row_index = i
                result.rows[:] = kept
                _recount(result, removed)
            earlier = [r.rows[-1].txn_date for r in statements[:index] if r.rows]
            if earlier and result.rows:
                previous_end, start = max(earlier), result.rows[0].txn_date
                if (start - previous_end).days > 3:
                    result.issues.append(
                        ExtractionIssue(
                            code="PERIOD_GAP",
                            page_number=result.rows[0].page_number,
                            message=f"{(start - previous_end).days} days between "
                            f"{previous_end} and {start} with no statement.",
                        )
                    )


__all__ = ["VERSION", "BankRow", "ExtractionResult", "dedupe_statements", "extract_bank_statement"]
