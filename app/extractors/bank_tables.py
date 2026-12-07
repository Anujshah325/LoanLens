"""
app/extractors/bank_tables.py
-----------------------------
Format-agnostic table reading for bank statements (M06 §3.1 steps 2–4, D-008).

Two readers produce the same `RawTable`:
1. `lines`  — pdfplumber's ruled-table detector (works when the statement draws cell borders);
2. `words`  — word-position clustering anchored on the header row's columns (works for
   unruled statements, where pdfplumber's "text" strategy splits words mid-way).

Column mapping to the standard schema is rule-based (synonyms); the LLM column mapper is only
called by the extractor when the rules leave required columns unmapped.
"""

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any

from app.extractors.common import parse_amount, parse_date

STANDARD_FIELDS = (
    "date",
    "value_date",
    "narration",
    "reference",
    "debit",
    "credit",
    "amount",
    "dr_cr",
    "balance",
)

_EXACT: dict[str, str] = {
    # date
    "date": "date",
    "txn date": "date",
    "txn dt": "date",
    "transaction date": "date",
    "tran date": "date",
    "trans date": "date",
    "posting date": "date",
    "post date": "date",
    "post dt": "date",
    # value date
    "value date": "value_date",
    "value dt": "value_date",
    # narration
    "narration": "narration",
    "particulars": "narration",
    "description": "narration",
    "details": "narration",
    "remarks": "narration",
    "transaction details": "narration",
    # reference
    "chq/ref no": "reference",
    "chq/ref": "reference",
    "chq no": "reference",
    "cheque no": "reference",
    "ref no": "reference",
    "ref": "reference",
    "reference": "reference",
    "utr": "reference",
    "instrument id": "reference",
    # amounts
    "debit": "debit",
    "withdrawal": "debit",
    "withdrawals": "debit",
    "dr": "debit",
    "paid out": "debit",
    "credit": "credit",
    "deposit": "credit",
    "deposits": "credit",
    "cr": "credit",
    "paid in": "credit",
    "amount": "amount",
    "transaction amount": "amount",
    "dr/cr": "dr_cr",
    "cr/dr": "dr_cr",
    "type": "dr_cr",
    # balance
    "balance": "balance",
    "closing balance": "balance",
    "running balance": "balance",
    "available balance": "balance",
}


def normalise_header(text: str) -> str:
    """'Withdrawal (Rs.)' → 'withdrawal'; 'Ref No.' → 'ref no'; 'Dr / Cr' → 'dr/cr'."""
    s = re.sub(r"\([^)]*\)", " ", text.lower())
    s = s.replace(".", " ").replace(":", " ")
    s = re.sub(r"\s*/\s*", "/", s)
    return " ".join(s.split())


def map_header_cell(text: str) -> str | None:
    """Standard field for one header cell, or None if it is not a known column."""
    n = normalise_header(text)
    if not n:
        return None
    if n in _EXACT:
        return _EXACT[n]
    if "balance" in n:
        return "balance"
    if re.search(r"\b(?:dr/cr|cr/dr)\b", n):
        return "dr_cr"
    if "value" in n and re.search(r"\b(?:date|dt)\b", n):
        return "value_date"
    if re.search(r"\b(?:date|dt)\b", n):
        return "date"
    if re.search(r"narration|particular|description|details|remarks", n):
        return "narration"
    if re.search(r"\b(?:withdrawal|debit|paid out)", n):
        return "debit"
    if re.search(r"\b(?:deposit|credit|paid in)", n):
        return "credit"
    if "amount" in n or n in ("amt",):
        return "amount"
    if re.search(r"\b(?:chq|cheque|ref|reference|utr|instrument)\b", n):
        return "reference"
    return None


def map_header(cells: list[str]) -> dict[int, str]:
    """Column index → standard field. The first column claiming a field wins; a second date
    column becomes value_date if none was mapped."""
    mapping: dict[int, str] = {}
    used: set[str] = set()
    for i, cell in enumerate(cells):
        fld = map_header_cell(cell or "")
        if fld is None:
            continue
        if fld in used:
            if fld == "date" and "value_date" not in used:
                fld = "value_date"
            else:
                continue
        mapping[i] = fld
        used.add(fld)
    return mapping


def is_header_row(cells: list[str]) -> bool:
    """>= 3 cells name distinct known columns."""
    return len(set(map_header(cells).values())) >= 3


def looks_like_header(cells: list[str], next_cells: list[str] | None) -> bool:
    """Structural header test for headers the synonyms don't know: >= 4 text-only cells (no
    dates, no amounts) directly above a row that contains a date. Such a header's mapping is
    then incomplete, which sends it to the LLM column mapper."""
    filled = [c for c in cells if c]
    if len(filled) < 4 or next_cells is None:
        return False
    if any(parse_date(c) or parse_amount(c) is not None for c in filled):
        return False
    return any(parse_date(c) for c in next_cells if c)


def mapping_complete(mapping: dict[int, str]) -> bool:
    """Required to read rows: date, narration and a direction (debit+credit or amount+dr_cr).
    A balance column is not required (without it rows are extracted but not checkable)."""
    fields = set(mapping.values())
    has_direction = {"debit", "credit"} <= fields or {"amount", "dr_cr"} <= fields
    return {"date", "narration"} <= fields and has_direction


def format_fingerprint(header: list[str]) -> str:
    norm = "|".join(normalise_header(h or "") for h in header)
    return hashlib.sha256(f"{norm}#{len(header)}".encode()).hexdigest()


# --- raw tables ----------------------------------------------------------------------------


@dataclass
class RawRow:
    cells: list[str]
    # Vertical gap (points) between this line and the previous line of the table; only known
    # for the words reader. Used to tell wrapped narration from unrelated text below a table.
    gap_before: float | None = None


@dataclass
class ColumnGeometry:
    """Header cell x-ranges, reused on following pages that have no header row."""

    spans: list[tuple[float, float]]


@dataclass
class RawTable:
    page_number: int
    method: str  # "lines" | "words"
    header: list[str] | None  # None → continuation page, reuse the previous mapping
    rows: list[RawRow] = field(default_factory=list)
    geometry: ColumnGeometry | None = None


def _clean(cell: Any) -> str:
    return " ".join(str(cell).split()) if cell is not None else ""


def read_ruled_table(page: Any, page_number: int, expected_cols: int | None) -> RawTable | None:
    """pdfplumber line strategy. Returns the table with a header row, or (for continuation
    pages) a table with the expected column count and no header."""
    try:
        tables = page.extract_tables()
    except Exception:
        return None
    for table in tables:
        rows = [[_clean(c) for c in r] for r in table if r and any(c for c in r)]
        if not rows or max(len(r) for r in rows) < 4:
            continue
        for i, row in enumerate(rows):
            if is_header_row(row):
                return RawTable(page_number, "lines", row, [RawRow(r) for r in rows[i + 1 :]])
        for i, row in enumerate(rows[:-1]):
            if looks_like_header(row, rows[i + 1]):
                return RawTable(page_number, "lines", row, [RawRow(r) for r in rows[i + 1 :]])
        if expected_cols and all(len(r) == expected_cols for r in rows):
            return RawTable(page_number, "lines", None, [RawRow(r) for r in rows])
    return None


# --- words reader --------------------------------------------------------------------------

_LINE_TOLERANCE = 2.5  # points: words whose tops differ by less are on the same line
_CELL_GAP = 4.5  # points: a horizontal gap wider than this separates two cells


def _lines(words: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    lines: list[list[dict[str, Any]]] = []
    for w in sorted(words, key=lambda w: (round(w["top"], 1), w["x0"])):
        if lines and abs(lines[-1][0]["top"] - w["top"]) <= _LINE_TOLERANCE:
            lines[-1].append(w)
        else:
            lines.append([w])
    for line in lines:
        line.sort(key=lambda w: w["x0"])
    return lines


def _cells(line: list[dict[str, Any]]) -> list[tuple[float, float, str]]:
    """Merge a line's words into cells separated by gaps wider than _CELL_GAP."""
    cells: list[list[Any]] = []
    for w in line:
        if cells and w["x0"] - cells[-1][1] <= _CELL_GAP:
            cells[-1][1] = w["x1"]
            cells[-1][2] += " " + w["text"]
        else:
            cells.append([w["x0"], w["x1"], w["text"]])
    return [(c[0], c[1], c[2]) for c in cells]


_ALIGN_TOLERANCE = 3.0  # points


def _assign(cell: tuple[float, float, str], spans: list[tuple[float, float]]) -> int:
    """Column for a data cell, by alignment with the header cells:
    1. the cell's left edge, right edge or centre lines up with exactly one header
       (left-aligned text, right-aligned amounts under right-aligned headers, centred cells);
    2. otherwise the column whose span starts at or before the cell, using the headers' left
       edges as boundaries. This handles right-aligned amounts under LEFT-aligned headers,
       which sit in the gap between their header and the next one (an overlap or
       nearest-centre rule assigns them to the wrong column)."""
    x0, x1, _ = cell
    centre = (x0 + x1) / 2
    for edge in ("left", "right", "centre"):
        matches = [
            i
            for i, (h0, h1) in enumerate(spans)
            if (edge == "left" and abs(x0 - h0) <= _ALIGN_TOLERANCE)
            or (edge == "right" and abs(x1 - h1) <= _ALIGN_TOLERANCE)
            or (edge == "centre" and abs(centre - (h0 + h1) / 2) <= _ALIGN_TOLERANCE)
        ]
        if len(matches) == 1:
            return matches[0]
    column = 0
    for i, (h0, _h1) in enumerate(spans):
        if h0 - _ALIGN_TOLERANCE <= x0:
            column = i
    return column


def read_word_table(
    page: Any, page_number: int, previous: ColumnGeometry | None
) -> RawTable | None:
    """Word-position reader on a pdfplumber page (see `read_word_table_from_words`)."""
    try:
        words = page.extract_words(keep_blank_chars=False, use_text_flow=False)
    except Exception:
        return None
    return read_word_table_from_words(list(words), page_number, previous)


def read_word_table_from_words(
    words: list[dict[str, Any]], page_number: int, previous: ColumnGeometry | None
) -> RawTable | None:
    """Word-position reader. Uses this page's header row, or the previous page's column
    geometry when the page has no header (continuation page)."""
    if not words:
        return None
    lines = _lines(words)
    header_idx, spans, header = None, None, None
    for i, line in enumerate(lines):
        cells = _cells(line)
        texts = [c[2] for c in cells]
        if len(cells) >= 3 and is_header_row(texts):
            header_idx, header = i, texts
            spans = [(c[0], c[1]) for c in cells]
            break
    if spans is None and previous is None:
        for i, line in enumerate(lines[:-1]):
            cells = _cells(line)
            next_texts = [c[2] for c in _cells(lines[i + 1])]
            if looks_like_header([c[2] for c in cells], next_texts):
                header_idx, header = i, [c[2] for c in cells]
                spans = [(c[0], c[1]) for c in cells]
                break
    if spans is None:
        if previous is None:
            return None
        spans, header_idx = previous.spans, -1

    rows: list[RawRow] = []
    prev_bottom = max(w["bottom"] for w in lines[header_idx]) if header_idx >= 0 else None
    for line in lines[header_idx + 1 :]:
        top = min(w["top"] for w in line)
        bottom = max(w["bottom"] for w in line)
        values = [""] * len(spans)
        for cell in _cells(line):
            col = _assign(cell, spans)
            values[col] = f"{values[col]} {cell[2]}".strip()
        gap = (top - prev_bottom) if prev_bottom is not None else None
        rows.append(RawRow(values, gap))
        prev_bottom = bottom
    return RawTable(page_number, "words", header, rows, ColumnGeometry(spans))


_PIPE_SEP_RE = re.compile(r"^[\s|:-]+$")


def read_pipe_table(page_text: str, page_number: int, expected_cols: int | None) -> RawTable | None:
    """Markdown pipe-table reader for LLM_VISION transcribed pages (`| col | col |`)."""
    parsed_rows: list[list[str]] = []
    for raw_line in page_text.splitlines():
        stripped = raw_line.strip()
        if "|" not in stripped or _PIPE_SEP_RE.match(stripped):
            continue
        inner = stripped.strip("|")
        cells = [_clean(c) for c in inner.split("|")]
        if len(cells) >= 3 and any(cells):
            parsed_rows.append(cells)

    if not parsed_rows or max(len(r) for r in parsed_rows) < 4:
        return None
    for i, row in enumerate(parsed_rows):
        if is_header_row(row):
            return RawTable(page_number, "pipe", row, [RawRow(r) for r in parsed_rows[i + 1 :]])
    for i, row in enumerate(parsed_rows[:-1]):
        if looks_like_header(row, parsed_rows[i + 1]):
            return RawTable(page_number, "pipe", row, [RawRow(r) for r in parsed_rows[i + 1 :]])
    if expected_cols and all(len(r) == expected_cols for r in parsed_rows):
        return RawTable(page_number, "pipe", None, [RawRow(r) for r in parsed_rows])
    return None
