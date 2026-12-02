# VISION.md — Goal, Users, Problem, Principles

## 1. Mission
**Help a lender's underwriter check, in minutes rather than hours, whether what a small-business (MSME) borrower declared on a loan application matches what their documents prove — with every finding backed by evidence, every number computed by code, every decision taken by a human, and everything on record.**

Product name (working): **LoanLens** (D-010). Trademark/domain availability not yet checked.

## 2. Who it is for
| Role | Who | What they do in LoanLens |
|---|---|---|
| **Customer** | Indian lenders making MSME loans: NBFCs, small finance banks, fintech lenders, co-operative banks | Buys/deploys LoanLens; owns policy profiles |
| **Primary user: Underwriter** | Credit analyst / underwriter at the lender | Reviews the analysis package, approves (refers for sanction) or rejects |
| **Admin** | Lender's operations / IT | Manages reviewers, API keys, policy profiles |
| **Intake system** | Lender's loan-origination system or ops staff | Creates applications with declared figures, uploads the documents (combined PDF or per-document files) |
| **Auditor** (read-only, later) | Internal audit / compliance | Verifies decisions and the audit chain |

LoanLens is used **by the lender** (the party giving the money), not by borrowers (D-002). Borrowers never call the API directly.

## 3. The problem
1. **Slow manual review.** Underwriters spend hours reading 6–12 months of bank statements plus GST returns, ITRs and financial statements.
2. **Income inflation and hidden debt.** Borrowers can make revenue look bigger (owner capital, self-transfers, loan disbursals or circular "round-trip" transactions counted as sales) or hide existing EMIs.
3. **Inconsistent judgement.** Different underwriters apply rules differently; thresholds live in people's heads.
4. **Accountability.** Lenders must be able to show who decided what, on which evidence, under which policy — and prove records weren't altered later.

## 4. What LoanLens does — the core loop
```
Intake system creates an APPLICATION with DECLARED figures + selects a POLICY PROFILE
        │
        ▼
Borrower's documents are uploaded as a SUBMISSION (versions kept), either way or mixed:
   (a) ONE combined PDF (unlabelled)   or   (b) ONE FILE PER DOCUMENT (PDF or image, labelled with its type)
        │
        ▼
READ: PDF text layer, or AI vision transcription for images/scans (verbatim only)
        │
        ▼
SPLIT / VERIFY: pages classified → DOCUMENTS with page ranges; labels checked; completeness check
        │
        ▼
EXTRACT (code): bank transactions, GST/ITR/financial figures, bureau loans, KYC identity
        │
        ▼
CLASSIFY (AI, fixed labels): what each bank transaction is (operating revenue, owner capital, EMI…)
        │
        ▼
METRICS (code): verified revenue, EMIs, FOIR, bounces, balances, cash share, round-trips…
        │
        ▼
RECONCILE (code): declared vs proven, document vs document, identity consistency → FINDINGS
        │
        ▼
AI REVIEW (AI): qualitative red flags (auditor remarks, notes) + plain-language explanations, all cited
        │
        ▼
POLICY (code): profile rules → RISK TIER 1–4
        │
        ▼
HUMAN GATE: underwriter sees the review package → APPROVE or REJECT (+ comments)
        │
        ├── APPROVE → status REFERRED_FOR_SANCTION (sent onward to the lender's sanctioning step)
        └── REJECT  → status REJECTED
        │
        ▼
CREDIT MEMO + DECISION + tamper-evident AUDIT EVENTS
```

## 5. Product principles (also enforced as rules in RULES.md §B)
1. **AI reads and explains; code calculates.** (R-09)
2. **Every finding cites its evidence** — document, page, transaction/field. (R-10)
3. **A human decides every case.** Tier sets priority and scrutiny, not whether a human looks. (R-11, D-012)
4. **Fail towards human review, never towards approval.** (R-12)
5. **Policy is data** — lender-owned, versioned YAML profiles. (R-13)
6. **Reproducible and audited** — checksums, policy/prompt/model versions on every run. (R-14)
7. **Neutral language** — no accusations. (R-15)

## 6. MVP success criteria (measured on the M16 synthetic evaluation set by M15)
| ID | Metric | Target |
|---|---|---|
| SC-1 | Upload → case `IN_REVIEW` for a pack with 12 months of bank statements + GST + ITR (~60 pages) | < 10 minutes |
| SC-2 | Page classification accuracy (M05) | >= 97% |
| SC-3 | Bank statement rows passing running-balance validation on layouts **not** used during development | >= 98% of rows |
| SC-4 | Transaction classification accuracy (M07) | >= 95% |
| SC-5 | Recall of planted anomalies (all persona types) | >= 90% |
| SC-6 | Precision of findings | >= 80% |
| SC-7 | Findings with resolvable citations | 100% |
| SC-8 | Numbers in metrics/findings/memo produced by code, not LLM | 100% |
| SC-9 | Cases reaching a human decision (no auto-decision path) | 100% |
| SC-10 | Audit chain verifies on untouched data and detects a single altered/deleted row | 100% |
| SC-11 | Bank rows read by AI vision (image uploads) passing running-balance validation | >= 95% |

## 7. Non-goals for the MVP
- Making credit decisions automatically, or sanctioning/disbursing loans.
- Borrower-facing UI or borrower accounts.
- Live data integrations (Account Aggregator, GSTN APIs, credit bureau APIs, core banking). Input is uploaded files only — PDFs and images (D-031).
- A dedicated OCR engine. Images and scanned pages are read by LLM vision transcription (D-032); a dedicated OCR may be evaluated in P4-04.
- Multi-tenant SaaS, billing, SSO. (Single lender per deployment for now.)
- Full web UI (API first; a simple underwriter UI is Phase 4 — D-005).
- Real borrower data before Phase 4 security hardening (D-004, R-17).

## 8. Business configurability
- **Loan segments and ticket sizes are configurable** through policy profiles (D-006). Nothing about a specific segment is hard-coded.
- Required documents per profile are configurable. Missing documents never block analysis; they become findings (D-007).
- Bank statement formats are not known in advance; extraction is format-agnostic and self-validating (D-008).
