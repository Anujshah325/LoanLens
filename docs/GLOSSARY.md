# GLOSSARY.md — Terms Used in LoanLens

## Project terms (use exactly these words in code and docs)
| Term | Meaning |
|---|---|
| **Application** | One loan request from one borrower to the lender, with declared figures and a selected policy profile. Table `loan_applications`. |
| **Declared figures** | What the borrower stated on the application: monthly revenue, existing EMIs, requested amount, tenure, identity details. |
| **Submission** | One version of an application's document set: one or more files (a combined PDF, labelled per-document files, or both — D-031). An application can have several submissions (versions); only the latest is analysed. |
| **Submission file** | One uploaded file (PDF, JPEG or PNG) inside a submission, optionally labelled with a `declared_doc_type`. |
| **Carry forward** | Starting a new submission by copying the files of the previous one, to add or replace a single document without re-uploading the rest. |
| **Document** | A contiguous range of pages inside one file that M05 identified as one document of one type (e.g. "bank statement Apr–Sep 2026, pages 3–14"). |
| **Label verification** | M05 checking that a labelled file really is the declared document type; mismatch → `FND_DOC_TYPE_MISMATCH`. |
| **Vision transcription** | Reading an image or scanned page by asking a vision-capable LLM to copy its text verbatim (no calculation) — D-032. |
| **Manifest** | The list of documents found in a submission, with type, page range and confidence. |
| **Page classification** | Assigning a document type to each page of a submission (M05). |
| **Extraction** | Turning a document's pages into typed data (transactions, GST figures, …) with code (M06). |
| **Transaction** | One row of a bank statement: date, narration, reference, debit or credit, balance. |
| **Category / label** | The class M07 assigns to a transaction (e.g. `OPERATING_REVENUE`, `OWNER_CAPITAL`, `EMI_REPAYMENT`). |
| **Metric** | A number computed by code (M08) from extracted data, e.g. verified monthly revenue, FOIR. |
| **Finding** | A flagged issue with code, severity, description and citations, produced by rules (M09) or the AI review (M10). |
| **Citation** | A pointer to evidence: document id + page number (+ transaction id or field). |
| **Policy profile** | A lender-owned YAML file defining one loan product's rules: ticket size, required documents, tolerances, limits, tier rules (M11). |
| **Risk tier** | Integer 1 (lowest) – 4 (highest) computed by the policy engine. Sets review priority/scrutiny. |
| **Analysis run** | One execution of the workflow over one submission with one policy version. Has a LangGraph `thread_id`. |
| **Review package** | Everything the underwriter needs for one decision: manifest, metrics, findings, tier, memo draft. |
| **Human gate** | The workflow pause where an underwriter must decide. |
| **Decision** | `APPROVED` (→ `REFERRED_FOR_SANCTION`) or `REJECTED`, with comments, by an authenticated underwriter. |
| **Referred for sanction** | The case passed underwriting review and is sent onward to the lender's sanctioning authority/system. LoanLens does not sanction loans itself. |
| **Reviewer** | Any authenticated user/system with an API key and a role (ADMIN, UNDERWRITER, INTAKE). |
| **Audit event** | One append-only, hash-chained ledger row recording a state change (M14). |
| **Persona** | A synthetic borrower profile used by M16 to generate test PDFs with known (planted) issues. |
| **Ground truth** | The labels M16 writes alongside each synthetic PDF (true page types, true transaction categories, planted anomalies) used by M15 to measure accuracy. |
| **Mock mode** | Running the workflow without an LLM (no provider configured); only allowed in tests/dev. |

## Indian finance and lending terms
| Term | Meaning |
|---|---|
| **MSME** | Micro, Small and Medium Enterprises — small businesses; the borrower segment. |
| **NBFC** | Non-Banking Financial Company — a lender that is not a bank; a primary customer type. |
| **Underwriter** | The lender's credit analyst who assesses the application. |
| **Sanction** | Formal approval of a loan by the lender's authority (after underwriting). |
| **Ticket size** | The loan amount requested. |
| **Tenure** | Loan duration in months. |
| **EMI** | Equated Monthly Instalment — the fixed monthly loan repayment. |
| **FOIR** | Fixed Obligations to Income Ratio = (all monthly EMIs incl. proposed) / monthly income. Lower is better. |
| **DSCR** | Debt Service Coverage Ratio = cash available for debt service / debt service due (principal + interest). Above 1 means the business can pay. |
| **ABB** | Average Bank Balance — average of daily (or periodic) balances over a period. |
| **Bounce / return** | A cheque, ECS or NACH debit that failed (often "insufficient funds"); appears as "RTN", "RETURN", "CHQ RET", "NACH RTN" plus a charge. |
| **NEFT / RTGS / IMPS / UPI** | Indian electronic payment rails; appear in narrations. |
| **NACH / ECS / ACH** | Automated recurring debit mandates, commonly used for EMIs. |
| **Round-tripping** | Money sent out and coming back (or in and out) between the same parties to inflate apparent turnover. |
| **Owner capital introduction** | Money the owner puts into the business; not revenue. |
| **GST** | Goods and Services Tax. |
| **GSTIN** | 15-character GST identification number (contains the PAN at positions 3–12). |
| **GSTR-1** | Monthly/quarterly return of outward supplies (sales). |
| **GSTR-3B** | Monthly summary return: taxable turnover and tax paid. Main source of GST turnover. |
| **ITR** | Income Tax Return. ITR-3/ITR-4 are used by businesses/professionals. |
| **AY / FY** | Assessment Year / Financial Year. FY runs April–March; AY is the year after the FY (FY 2025-26 → AY 2026-27). |
| **PAN** | Permanent Account Number — 10-character tax ID (`AAAAA9999A`). |
| **Udyam** | MSME registration (`UDYAM-XX-00-0000000`). |
| **IFSC** | 11-character bank branch code (`AAAA0XXXXXX`). |
| **Credit bureau report** | Report from CIBIL / CRIF / Experian / Equifax listing existing loans, overdues and enquiries. |
| **DPD** | Days Past Due — how late a loan payment is. |
| **Auditor qualification** | A reservation in the auditor's report ("qualified opinion", "emphasis of matter") — a red flag. |
| **Related party** | Person/entity connected to the business owner (family, group companies). |
| **Lakh / crore** | 1 lakh = 1,00,000 (100 thousand); 1 crore = 1,00,00,000 (10 million). Indian digit grouping. |
| **Account Aggregator** | India's consent-based financial data-sharing framework (future integration, not MVP). |
| **DPDP Act** | India's Digital Personal Data Protection Act, 2023 — relevant before handling real data (Phase 4). |
