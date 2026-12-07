# M06 — Extractors

| Status | Phase | Code |
|---|---|---|
| Bank statements DONE (P1-07; vision bank pages verified in P1-15); legacy `parser.py` retired in P1-14; GST/ITR Phase 2, others Phase 3 | Bank: 1 (P1-07/P1-15) · GST/ITR: 2 · Financials/Bureau/KYC/Loans: 3 | `app/extractors/{__init__.py (registry), common.py, bank_tables.py, bank_statement.py}`, later `gst.py, itr.py, financials.py, bureau.py, kyc.py, loan_statement.py`; `app/prompts/column_mapper.py`; run by `app/services/document_pipeline.py` |

## 1. Purpose
Turn each document (pages from M05) into **typed, validated data** using deterministic code. The LLM may only help map unknown table headers to standard columns; it never reads or produces amounts (R-09).

## 2. Common rules (all extractors)
- Interface:
```python
class Extractor(Protocol):
    doc_type: DocumentType
    version: str  # e.g. "bank-1.0.0", stored in documents.extractor_version
    def extract(self, pdf_path: Path, document: DocumentDraft, pages: list[PageClassification], *, llm: LLMClient | None) -> ExtractionResult
class ExtractionResult(BaseModel):
    status: ExtractionStatus           # EXTRACTED | PARTIAL | FAILED | SKIPPED
    summary: dict                      # → documents.extraction_summary
    rows: list[BaseModel]              # typed rows for the doc-specific table
    issues: list[ExtractionIssue]      # {code, page_number, message} → become SYSTEM/DOC findings in M09
```
- Registry `EXTRACTORS: dict[DocumentType, Extractor]` (`app/extractors/__init__.py`, empty until P1-07); types without an extractor yet → `SKIPPED` with `extraction_summary.reason = "no_extractor_yet"` (UNKNOWN/OTHER → `"not_extractable"`). Set by `app/services/document_pipeline.py`.
- Every row carries `page_number` (1-based in the submission) for citations.
- `common.py` provides: `parse_amount(str) -> Decimal | None`, `parse_date(str) -> date | None` (day-first), `normalise_text`, `mask_account(str) -> "XXXX1234"`, regexes for PAN, GSTIN, IFSC, Udyam.
- `parse_amount` handles: `1,23,456.78`, `123456.78`, `₹ 1,234`, `Rs. 1,234.00`, `INR 1234`, `1,234.00 Cr`, `1,234.00 Dr`, `(1,234.00)` → negative, `-1,234.00`, blanks/`-`/`—` → None. Returns `Decimal` with exact string digits.
- Never guess: a value that cannot be parsed is `None` and produces an issue, not a fabricated number.

---

## 3. Bank statement extractor (Phase 1) — format-agnostic (D-008)

### 3.1 Steps
1. **Header metadata** (first page of the document, regex/keyword based): bank name (from a list of Indian bank names + IFSC prefix), account holder name, account number (stored masked), IFSC, statement period (`from … to …`), opening balance, closing balance, currency.
2. **Table extraction** per page:
   - Try `page.extract_tables()` with line strategy; if no table with ≥4 columns, try text strategy (`{"vertical_strategy": "text", "horizontal_strategy": "text"}`).
   - Fallback: word-position clustering — `page.extract_words()`, group by `top` into lines, infer column x-ranges from the header row's word positions.
3. **Header row detection:** the first row where ≥3 cells match header vocabulary.
4. **Column mapping** to the standard schema `{date, value_date, narration, reference, debit, credit, amount, dr_cr, balance}`:
   - Rules: synonyms table, e.g. date ← {date, txn date, transaction date, tran date, posting date}; narration ← {narration, particulars, description, details, remarks, transaction details}; reference ← {chq/ref no, cheque no, ref no, utr, instrument id}; debit ← {debit, withdrawal, withdrawals, dr, paid out}; credit ← {credit, deposit, deposits, cr, paid in}; amount ← {amount, transaction amount}; dr_cr ← {dr/cr, type, cr/dr}; balance ← {balance, closing balance, running balance, available balance}.
   - If rules leave required columns unmapped (date, narration, balance, and either debit+credit or amount+dr_cr), call the **LLM column mapper** with only the header row text and 3 sample rows **with digits masked** (`9` → `#`) — structured output `{"mapping": {"<column_index>": "<standard_field>|ignore"}}`. The LLM sees structure, not amounts.
   - The mapping found on the first page is reused for following pages of the same document (re-detected if a page has its own header).
5. **Row assembly:** a row starts when the date column parses as a date; lines without a date are continuation lines whose text is appended to the previous row's narration (multi-line narrations).
6. **Parsing:** dates day-first; amounts via `parse_amount`; with `amount + dr_cr`, direction from `dr_cr`; with separate columns, exactly one of debit/credit must be non-empty (else issue `ROW_AMBIGUOUS_AMOUNT`).
7. **Running-balance validation** (the key self-check):
   - For row i>0: `expected = balance[i-1] + credit[i] − debit[i]`; `balance_check_ok = (abs(expected − balance[i]) <= 0.01)`.
   - First row: check against opening balance if found, else `None`.
   - Statements printed newest-first: detect by date order (descending) and validate in reverse.
   - If the check fails for a row but swapping debit/credit makes it pass → the mapping is wrong: try swapped mapping for the whole document and keep the mapping with more passing rows (logged).
   - Stats in summary: `rows_total`, `rows_balance_ok`, `rows_balance_failed`, `balance_ok_ratio`.
   - Closing balance (if printed) must equal the last row's balance → issue `CLOSING_BALANCE_MISMATCH` otherwise.
8. **Status:** `EXTRACTED` if `balance_ok_ratio >= 0.98`; `PARTIAL` if `>= 0.90` or not checkable (no balance column); `FAILED` if `< 0.90` or zero rows. (M09 converts PARTIAL/FAILED into findings; thresholds are profile-configurable in M11 `extraction` section.)
9. **Derived fields (deterministic):**
   - `counterparty_key`: from narration — strip rail prefixes (`NEFT/`, `RTGS/`, `IMPS/`, `UPI/`, `ACH/`, `NACH/`, `ECS/`, `TRF/`, `BY TRANSFER`, `TO TRANSFER`), remove refs/digits ≥6 long and UPI handles' domain, uppercase, collapse spaces, take the first meaningful name segment (≤60 chars).
   - `rule_tags`: `BOUNCE_PATTERN` (regex: `RETURN|RTN|RETD|REVERSAL OF|INSUFF|INSUFFICIENT|CHQ RET|ECS RET|NACH RTN|BOUNCE|DISHONOU?R`), `BOUNCE_CHARGE` (`RETURN CHG|BOUNCE CHG|CHQ RTN CHGS|NACH RTN CHG`), `NACH_ECS` (`NACH|ECS|ACH`), `CASH` (`CASH DEP|CASH DEPOSIT|BY CASH|CASH WDL|ATM WDL|ATW`), `UPI`, `NEFT`, `RTGS`, `IMPS`, `CHEQUE` (`CHQ|CLG|CLEARING`), `INTEREST` (`INT\.? ?PD|INTEREST CREDIT|INT CR`), `SELF_HINT` (`SELF|OWN A/C|OWN ACCOUNT|SWEEP`), `LOAN_HINT` (`LOAN|DISB|DISBURSAL|EMI|FINSERV|FINANCE|CAPITAL`), `TAX_HINT` (`GST|TDS|CBDT|TAX`), `SALARY_HINT` (`SALARY|SAL |PAYROLL`).
10. **Overlap de-duplication** across multiple statements of the same masked account: same (txn_date, amount, direction, balance) → keep the first, record `duplicates_removed` in the summary.

### 3.2 Summary JSON (`documents.extraction_summary` for BANK_STATEMENT)
```json
{ "bank_name": "…", "account_holder": "…", "account_number_masked": "XXXX1234", "ifsc": "…",
  "period_start": "2026-04-01", "period_end": "2026-09-30",
  "opening_balance": "12345.67", "closing_balance": "23456.78",
  "rows_total": 412, "rows_balance_ok": 410, "rows_balance_failed": 2, "balance_ok_ratio": "0.995146",
  "newest_first": false, "mapping_method": "RULE|LLM", "format_fingerprint": "sha256 of normalised header row + column count",
  "duplicates_removed": 0 }
```

### 3.3 Issue codes (bank)
`NO_TABLE_FOUND`, `HEADER_NOT_FOUND`, `MAPPING_INCOMPLETE`, `ROW_UNPARSEABLE_DATE`, `ROW_AMBIGUOUS_AMOUNT`, `BALANCE_CHECK_FAILED` (aggregated with page numbers), `CLOSING_BALANCE_MISMATCH`, `PERIOD_GAP` (missing days between consecutive statements > 3 days), `LLM_MAPPING_UNAVAILABLE`.

---

## 4. GST return extractor (Phase 2)
- Recognise GSTR-3B (monthly summary) and GSTR-1 (outward supplies) pages.
- Extract per return: GSTIN, return type, return period (`YYYY-MM`; for quarterly returns, record the quarter's end month and flag `quarterly=true` in summary), taxable value of outward supplies (3B table 3.1(a)), total tax (IGST+CGST+SGST+cess), filing date (ARN date) if present.
- Rows → `gst_filings`. Summary: `gstin`, `periods_found`, `periods_missing` (gaps within the covered range), `late_filings` (filing date after the due date: 20th of the next month for monthly 3B — default, configurable in M11).
- Validation: GSTIN format and check digit is NOT validated in MVP (format only); IGST+CGST+SGST consistency where printed.

## 5. ITR extractor (Phase 2)
- Identify form (ITR-3/ITR-4/ITR-V acknowledgement), assessment year, PAN, name, gross turnover/receipts (ITR-4 presumptive section, ITR-3 P&L), business income, gross total income, total income, tax paid, filing/acknowledgement date.
- Rows → `itr_filings`. Acknowledgement (ITR-V) pages give totals only — fine for MVP.

## 6. Financial statement extractor (Phase 3)
- Locate the P&L and balance sheet pages; find line items by label synonyms (revenue from operations / sales / turnover; other income; total expenses; depreciation and amortisation; finance costs; profit before tax; profit after tax / net profit; borrowings (long + short term) → total_debt; total equity / net worth (share capital + reserves); total current assets; total current liabilities). Use the **current-year** column (the first numeric column after the label, verified by a header containing the latest year).
- Auditor's opinion: search the auditor's report for "qualified opinion" / "adverse opinion" / "disclaimer of opinion" / "emphasis of matter" / "unqualified" or "true and fair view" without qualification → `AuditorOpinion`.
- Units: detect "(₹ in lakhs)", "(in thousands)", "(Rs. in crores)" headers and scale to rupees (record `unit_multiplier` in summary). Wrong unit detection is a classic error — if no unit header is found, record issue `UNIT_UNKNOWN` (assume rupees).
- Long reports: process page by page; the AI review (M10) handles notes text separately.

## 7. Bureau report extractor (Phase 3)
- Score, report date, enquiries in last 6/12 months → summary.
- Per account: lender, type, ownership (individual/joint/guarantor), sanctioned amount, current balance, EMI (if printed), max DPD in last 12 months (from the DPD grid: max numeric value, `STD`/`000`/`XXX` = 0), status (active/closed/settled/written-off).

## 8. KYC extractor (Phase 3)
- PAN card / PAN mentions, GST registration certificate (GSTIN, legal name, trade name, registration date), Udyam certificate (number, enterprise name, type).
- Rows → `kyc_identities`. Also harvest identifiers seen in other documents (GSTIN on GST pages, PAN on ITR) — done by M09 from the respective tables, not duplicated here.

## 9. Existing loan statement extractor (Phase 3)
- Lender, loan type, loan account (masked), sanctioned amount, outstanding principal, EMI, rate, remaining tenure → `existing_loans`.

## 10. Configuration
`BANK_BALANCE_TOLERANCE` (0.01), extraction thresholds come from the policy profile `extraction` section (M11) with defaults 0.98/0.90; `COLUMN_MAPPER_SAMPLE_ROWS` (3).

## 11. Tests and acceptance
- `parse_amount` / `parse_date` table tests (all formats in §2, invalid inputs).
- Bank: per-layout fixtures from M16 (4 dev layouts in unit tests); newest-first statement; multi-line narrations; swapped debit/credit detection; overlap de-dup; closing balance mismatch; no balance column → PARTIAL.
- Held-out layout evaluation (M15): >= 98% rows balance-ok (SC-3).
- GST/ITR/financials/bureau/KYC: fixtures per M16 generators; unit-multiplier tests; auditor-opinion classification tests.

## 11a. Implementation notes (P1-07)
- **Accuracy:**
  - 6 layouts (dev L1–L4, held-out L5/L6), all personas, 60 combined-PDF cases through read → split → extract: **8,427/8,427 rows exact** (date, direction, amount, balance, narration, submission page number);
  - **100% of rows pass the balance check** (SC-3 target ≥ 98%);
  - header metadata found in every case.
- **Tests:**
  - 87 unit tests (`tests/unit/test_bank_extractor.py`) and 5 real-Postgres tests (`tests/integration/test_bank_extraction_postgres.py`);
  - 6 deliberate code breaks, each caught: tolerance, newest-first, wrapped narration, column assignment, swap detection, de-duplication.
- **Table reading (D-043):**
  - the **word-position reader is primary**, the ruled-table detector the fallback. pdfplumber's "text" strategy splits words on unruled pages, so it is not used;
  - columns are assigned by **alignment** with the header cells (left edge, right edge or centre within 3 pt). Otherwise the column is the one whose header starts at or before the cell. An overlap / nearest-centre rule put right-aligned amounts under left-aligned headers into the wrong column (found on L2);
  - wrapped narration = undated lines ≤ 4 pt under the previous line with text only in narration/reference. Footers and notes are ignored.
- **Header detection:**
  - ≥ 3 synonym-known columns; otherwise a structural fallback (≥ 4 text-only cells directly above a dated row), whose incomplete mapping goes to the LLM column mapper (D-046);
  - balance is **not** required to read rows; without it the document is PARTIAL (not checkable).
- **LLM column mapper:** header + 3 sample rows with every digit masked. Uses the pipeline's LLM (`get_llm("splitter")`; a separate `column_mapper` purpose can come later). One call per distinct header fingerprint. No LLM → issue `LLM_MAPPING_UNAVAILABLE`, document FAILED.
- **Directions:**
  - debit/credit columns need exactly one non-zero value;
  - with amount + Dr/Cr, a Cr/Dr marker printed on the amount itself is also accepted;
  - swapped columns are detected by comparing balance-check pass counts (`summary.direction_swapped`).
- **Order:** newest-first is detected when ≥ 90% of consecutive dates are non-increasing. Rows are **stored in chronological order** (`row_index` 1-based), each with the page it is printed on.
- **Summary** = §3.2 plus `currency`, `direction_swapped`, `issues` (list of `{code, page_number, message}`), and `reason` when SKIPPED. Per-row issue codes are capped at 20 entries plus one total entry (D-045). Constants: `BALANCE_TOLERANCE` 0.01, 3 sample rows (not settings yet).
- **Several statements of one account:** overlapping rows are dropped from later statements, and the balance stats are recomputed over the kept rows. A statement **entirely** contained in an earlier one becomes `SKIPPED` with `reason=duplicate_statement` (D-044), found when the same statement arrives as a labelled file and inside a combined PDF. Gaps > 3 days → `PERIOD_GAP`.
- **Pipeline:**
  - thresholds come from the profile's `extraction` section (defaults 0.98/0.90 if no active profile);
  - a crashing extractor makes only that document `FAILED` with `EXTRACTION_ERROR`;
  - transactions are upserted on (document_id, row_index) with deterministic ids. Extra rows from an earlier run of the same in-progress submission are deleted, and stale documents' transactions are deleted before the documents.
- **Performance:** the page reader (M05) keeps word boxes, so each page is parsed once. About 1.1 s per 12-page case end to end, down from 9.3 s when `extract_tables()` ran first on every page and pages were parsed twice. pdfplumber parsing (~70 ms/page) is now the floor.

## 12. Dependencies
M05 (documents/pages), LLM factory (column mapper only), M11 (thresholds), M16 (fixtures).
