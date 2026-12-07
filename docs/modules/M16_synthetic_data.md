# M16 — Synthetic Data Generator

| Status | Phase | Code |
|---|---|---|
| DONE (Phase-1 v1 PDFs + P1-15 degraded PNG/JPEG/image-only PDF rendering + EV-01 splits & checksums; Phase-2/3 doc types later) | 1 (P1-02, P1-15, EV-01), extended in 2–3 | `synth/{generate.py, splits.py, personas.py, ledger_sim.py, ground_truth.py, layouts/, docs/{builders.py, image_render.py}}`, output in `synth/output/` (git-ignored) |

## 1. Purpose
Produce realistic, **fully fictional** borrower document sets (combined PDFs, per-document files and images) with **known truth**, so we can develop, test and measure LoanLens without real borrower data (R-17, D-004). The generator is as important as the product: its ground truth is how we prove accuracy (M15).

## 2. Principles
- Deterministic: same `--seed` → byte-identical ground truth and identical PDF content.
- Fictional only: invented business and person names (from built-in word lists), invented bank names/branding (e.g. "Northwind Co-operative Bank" — no real bank names or logos, to avoid imitating real organisations), PAN/GSTIN/IFSC that match the **format** but use obviously synthetic patterns (e.g. PAN starting with `ZZ`, IFSC prefix `SYNB`).
- Arithmetically consistent: running balances, GST totals and ITR figures add up exactly (`Decimal`).
- Truth first: simulate the business's money flows → derive documents → render PDFs. Never draw numbers directly onto a PDF without them existing in the simulation.

## 3. Personas (Phase 1 set; each is a parameterised scenario)
| Persona | What is planted | Expected findings (ground truth) |
|---|---|---|
| `CLEAN` | Honest business; declared ≈ verified (±5%) | none above LOW (incidental allowed: volatility/concentration) |
| `OWNER_CAPITAL_INFLATION` | Declared revenue includes owner capital credits (labelled "CAPITAL INTRO", "OWN FUNDS", from owner's name) | `FND_REC_DECLARED_REVENUE_MISMATCH`, `FND_BANK_HIGH_NON_OPERATING_CREDITS`, `FND_BANK_OWNER_CAPITAL_AS_INFLOW` |
| `HIDDEN_EMI` | Recurring NACH debit to a lender not declared | `FND_REC_UNDISCLOSED_EMI` (+ possibly `FND_POL_FOIR_EXCEEDED`) |
| `ROUND_TRIPPING` | Large credits from party X returned to X within 1–3 days | `FND_BANK_ROUND_TRIPPING`, revenue mismatch |
| `FREQUENT_BOUNCES` | 3–6 NACH/cheque returns with charges | `FND_BANK_BOUNCES` (HIGH) |
| `CASH_HEAVY` | 40–60% of credits are cash deposits | `FND_BANK_HIGH_CASH_DEPOSITS` |
| `MISSING_DOCUMENT` | A required document left out of the pack | `FND_DOC_MISSING_REQUIRED` |
| `THIN_HISTORY` | Only 4 months of statements | `FND_BANK_INSUFFICIENT_HISTORY` |
| `NAME_MISMATCH` | Account holder name differs from business/applicant | `FND_ID_NAME_MISMATCH` |
Phase 2 adds `GST_MISMATCH`, `LATE_GST_FILING`, `ITR_MISMATCH`, `GSTIN_MISMATCH`. Phase 3 adds `QUALIFIED_AUDIT`, `GOING_CONCERN`, `UNDISCLOSED_BUREAU_LOAN`, `HIGH_DPD`, `PAN_MISMATCH`, `RELATED_PARTY_HEAVY`.
Personas can be combined (e.g. `HIDDEN_EMI + FREQUENT_BOUNCES`).

## 4. Simulation (`ledger_sim.py`)
- Inputs: persona params, seed, months (default 12), business size band.
- Generates daily transactions: customer receipts (UPI/NEFT/RTGS/cheque/POS settlement narrations from templates with fictional counterparties), supplier payments, salaries, rent/utilities, GST/TDS payments, bank charges, interest credits, EMIs (declared and hidden), owner capital, self transfers, cash deposits/withdrawals, bounces (return + charge pairs), round trips — per persona.
- Each transaction gets its **true category** (`TxnCategory`) for ground truth.
- Balances computed exactly from an opening balance; overdraft allowed for some personas.

## 5. Document rendering (`docs/`, `layouts/`)
- PDF library: **reportlab** (add as a dev dependency in P1-02; R-22). Text-based PDFs in P1-02.
- **Both upload modes** (D-031): each case is emitted as (a) one combined PDF and (b) a folder of per-document files with a `files.json` listing `{filename, declared_doc_type}`; some cases deliberately mislabel one file (ground truth `label_mismatch`) to test verification.
- **Images (P1-15):** render selected pages to PNG/JPEG (pdfplumber/pypdfium2 rendering + Pillow) and degrade them like phone photos or scans — slight rotation (±3°), blur, JPEG compression, uneven lighting, a few cases near the minimum resolution. Also produce image-only PDFs (scanned style). Ground truth marks these pages `source: image` so M15 can measure vision accuracy (SC-11).
- **Bank statement layouts:** at least 6 invented layouts that vary the things real banks vary: column order and names (Withdrawal/Deposit vs Debit/Credit vs single Amount + Dr/Cr), date formats, newest-first vs oldest-first, multi-line narrations, header blocks, page footers with page numbers, separate value-date column, balance with "Cr/Dr" suffix, ruled vs unruled tables. Layouts `L1–L4` are **development** layouts; `L5–L6` are **held out** (marked in ground truth; never used in unit-test fixtures) to measure generalisation (SC-3).
- Other pages: application form summary (declared figures), GST returns (Phase 2, GSTR-3B-like tables), ITR acknowledgement (Phase 2), financial statements with auditor's report and notes (Phase 3), bureau report (Phase 3), KYC certificates (Phase 3), loan statements (Phase 3) — all with fictional headers.
- **Combined PDF:** documents concatenated in a **shuffled order** (seeded), optionally with 1–2 irrelevant pages (`OTHER`, e.g. a cover letter) and occasionally a statement split by another document.

## 6. Ground truth (`ground_truth.json` per case)
```json
{
  "case_id": "case_0007", "seed": 42, "personas": ["HIDDEN_EMI"],
  "declared": { "requested_amount": "1500000.00", "declared_monthly_revenue": "500000.00", "declared_existing_emi_total": "0.00", "...": "..." },
  "policy_profile_key": "working_capital_small",
  "pages": [ { "page_number": 1, "doc_type": "APPLICATION_FORM" }, { "page_number": 2, "doc_type": "BANK_STATEMENT", "layout": "L5", "held_out": true } ],
  "documents": [ { "doc_type": "BANK_STATEMENT", "page_start": 2, "page_end": 9, "account_last4": "4821" } ],
  "transactions": [ { "page_number": 3, "txn_date": "2026-04-03", "direction": "CREDIT", "amount": "45000.00", "balance": "245000.00", "category": "OPERATING_REVENUE", "narration": "…" } ],
  "expected_metrics": { "verified_monthly_revenue": "498210.50", "detected_emi_total": "32500.00", "bounce_count": 0 },
  "planted_anomalies": [ { "type": "HIDDEN_EMI", "expected_finding": "FND_REC_UNDISCLOSED_EMI" } ],
  "expected_incidental": ["FND_POL_FOIR_EXCEEDED"]
}
```
Dataset folder: `synth/output/<name>/case_XXXX.pdf` + `case_XXXX.ground_truth.json` + `dataset.json` (seed, generator version, persona mix).

**Ground-truth rules (enforced in `synth/ledger_sim.py`):**
- `expected_metrics` keys use the **M08 catalogue names** (`window_months`, `cash_deposit_ratio`, `non_operating_credit_ratio`, `foir_ratio`, …). When the bank statement is deliberately left out, the bank metrics are `null`, because M08 never substitutes a stand-in value.
- `planted_anomalies` and `expected_incidental` are derived from the simulated numbers, using the **example profile thresholds** in `EXAMPLE_THRESHOLDS` (which mirror M09 §5 / M11 §3).
  - Every planted finding must clear its threshold. Otherwise generation raises `ValueError`; this catches personas that are too weak and impossible combinations such as `MISSING_DOCUMENT+HIDDEN_EMI`.
  - `expected_incidental` lists every other finding that legitimately fires, e.g. CASH_HEAVY → revenue mismatch.
- Persona strength is sized relative to window revenue: owner capital 40–60%, round trips 25–40%. This keeps planted findings well clear of the thresholds.
- Bounce charge rows are labelled `BOUNCE_RETURN` (M07 rule 1), but `bounce_count` counts returns only (M08).
- `EXAMPLE_THRESHOLDS` is **loaded from `policies/profiles/working_capital_small.yaml`** (via `app.engine.policy.validate_profile`), so the generator and the engine cannot drift apart (done in P1-03). The only constant left is the ₹1,00,000 owner-capital trigger, which M09 §5.2 fixes in the finding definition itself.

## 7. CLI
```bash
uv run python -m synth.generate --seed 42 --count 50 --name dev_v1 [--personas CLEAN,HIDDEN_EMI] [--months 12] [--layouts L1,L2,L3,L4,L5,L6]
```
Default persona mix: 30% CLEAN, rest evenly across others; at least one case per persona.

**Splits (EV-01, D-067).** `--split {dev,test,stress,ci}` fixes a disjoint seed range, the allowed
layouts and defaults (`synth/splits.py`):

| Split | Seeds | Layouts | Defaults |
|---|---|---|---|
| `dev` | 1–99,999 | L1–L4 | text PDFs, 12 months |
| `test` | 100,000–199,999 | L5–L6 (held out) only | 30% scanned, 12 months |
| `stress` | 200,000–299,999 | all | 100% scanned with `harsh` degradation (130 dpi, ±5°, blur 0.8), 24 months |
| `ci` | 300,000–399,999 | all | 25% scanned, 12 months |

The generator refuses to write into a non-empty dataset folder unless `--overwrite` is given.
`dataset.json` records the split, seed range, layouts (with held-out flags), image ratio,
degradation profile, a SHA-256 per file, and `dataset_sha256` over all files. Output is
byte-reproducible: same arguments give the same fingerprint.

## 8. Fixtures for tests
`tests/fixtures/` holds a handful of small generated PDFs (seed-fixed, dev layouts only) committed to git **only if** the user agrees (they're synthetic and small, < 200 KB each); otherwise tests generate them on the fly in a session fixture.

## 9. Tests and acceptance (P1-02)
- Determinism test (two runs, same seed → same ground truth hash).
- Balance consistency check over every generated statement.
- Every persona produces its planted pattern (checked on the simulation, independent of LoanLens).
- Held-out layouts flagged; no real bank names (check against a small deny-list).

## 10. Dependencies
Domain enums only (`DocumentType`, `TxnCategory`). Consumers: M05–M10 tests, M15.
