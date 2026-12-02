# END_TO_END_FLOW.md — How LoanLens Works, Step by Step

> A plain-language walkthrough of one loan application from start to finish, plus the infrastructure it needs. Technical details live in [ARCHITECTURE.md](ARCHITECTURE.md), [DATA_MODEL.md](DATA_MODEL.md), [API_SPEC.md](API_SPEC.md) and the module specs. This file describes the **target** system (what we are building), not the legacy code.

---

## 1. The people and systems involved
| Who | Role in the flow |
|---|---|
| **Borrower** | Small business asking for a loan. Gives documents to the lender. Never uses LoanLens directly. |
| **Intake** (lender's loan-origination system or ops staff, role `INTAKE`) | Creates the application and uploads the borrower's documents. |
| **LoanLens** | Reads, checks and analyses everything; prepares the review package. |
| **Underwriter** (role `UNDERWRITER`) | Reviews the package and decides: APPROVE (→ referred for sanction) or REJECT. |
| **Admin** (role `ADMIN`) | Manages users/API keys and policy profiles. |
| **Lender's sanction system** | Receives approved cases (via webhook or by polling) for final sanction — outside LoanLens. |

---

## 2. The flow in 10 steps

### Step 1 — Create the application (M03)
Intake calls `POST /applications` with the borrower's **declared figures** (monthly revenue, existing EMIs, loan amount, tenure, PAN/GSTIN…) and picks a **policy profile** (the lender's loan product, e.g. "working capital — small").
LoanLens checks formats and that the amount and tenure fit the profile.
→ Application status **DRAFT**. Audit event `APPLICATION_CREATED`.

### Step 2 — Upload the documents (M04) — two ways, can be mixed (D-031)
Intake opens a submission (`POST /applications/{id}/submissions`) and adds files:
- **Way A — one combined PDF:** one file with everything inside, no label. LoanLens will split it.
- **Way B — one file per document:** e.g. `bank_apr_sep.pdf` labelled `BANK_STATEMENT`, `gst_2025.pdf` labelled `GST_RETURN`, `pan.jpg` labelled `KYC`. Files can be **PDFs or images** (JPEG/PNG). LoanLens will verify each label.
Each file goes **directly to object storage (S3/MinIO)** through a presigned URL, so big files never pass through the API server.
Intake then calls `…/complete`.
→ Submission **RECEIVED**, application **SUBMITTED → PROCESSING**. A background job starts.
*Missing a document later?* Open a new submission with **carry forward** (copies the existing files) and add just the missing one — no re-upload. The new version replaces the old analysis (D-013, D-014).

### Step 3 — Check every file (M04, Celery worker)
For each file: is it really a PDF/JPEG/PNG? Not encrypted? Not too big? Image not too small? Compute its SHA-256 fingerprint.
Bad files are skipped and become findings; if **no** file is usable, the application goes to **FAILED** (Intake can fix and retry).
→ Audit event `SUBMISSION_RECEIVED` with every file's fingerprint and one `set_checksum` for the whole set.

### Step 4 — Read every page (M05)
- PDF pages with text: text is read directly (exact).
- **Images and scanned pages:** an AI vision model **copies the text verbatim** — it is not allowed to calculate or fix anything (D-032). These pages are marked "read by AI vision" so the underwriter knows.
All pages get one running page number across the submission, so every finding can say "see page 14".

### Step 5 — Split and verify documents (M05)
- **Unlabelled files (Way A):** each page is classified (bank statement, GST return, ITR, …) using keyword rules first, AI only for unclear pages; consecutive pages become documents.
- **Labelled files (Way B):** LoanLens checks the label. If a file labelled "bank statement" is actually a GST return, it raises **"document type mismatch"** and uses the real type.
- **Completeness:** the profile's required documents are compared with what was found. Missing ones do **not** stop the process (D-007); they become high-severity findings.
→ The **manifest**: list of documents with type and page range.

### Step 6 — Extract the data with code (M06)
Each document goes to its extractor: bank statements → transactions (date, narration, debit/credit, balance); GST → monthly turnover; ITR → declared income; and so on.
**Self-check:** for every bank row, *previous balance + credit − debit must equal the printed balance.* This catches misread digits — especially important for pages read by AI vision. Rows that fail are flagged; documents with many failures become PARTIAL/FAILED and are flagged for the underwriter.
→ Submission **PROCESSED**. Audit event `SUBMISSION_PROCESSED`.

### Step 7 — Analyse (M12 workflow: M07 → M08 → M09 → M10 → M11)
A durable workflow (LangGraph, saved in Postgres) runs:
1. **Classify transactions (AI, fixed labels):** each bank transaction is labelled — operating revenue, owner capital, loan disbursal, self transfer, EMI, cash, bounce… Unsure → "unclassified" (never counted as revenue).
2. **Compute metrics (code only):** verified monthly revenue, detected EMIs, proposed EMI, FOIR, bounces, average balance, cash share, round-trips, GST-vs-bank ratio, DSCR…
3. **Reconcile (code only):** declared vs proven (e.g. "declared ₹5,00,000/month, bank shows ₹3,12,450"), document vs document (GST vs bank, ITR vs GST), identity (PAN/GSTIN/names), completeness → **findings**, each with page citations.
4. **AI review (Phase 3):** reads auditor reports and notes for qualitative red flags (qualified opinion, related-party dealings, going-concern doubts) — must quote the page exactly; no numbers.
5. **Policy:** the profile's rules turn findings and metrics into a **risk tier 1–4** with reasons.
If any step fails, the case still continues with a "system" finding and at least tier 3 — failures push towards human review, never towards approval (R-12).
→ Application **IN_REVIEW**. Audit event `ANALYSIS_COMPLETED`. Webhook to the lender (optional).

### Step 8 — Underwriter review (M13)
The underwriter's queue lists cases highest-tier first. `GET /applications/{id}/review` returns one **review package**: declared vs verified figures, key metrics, all findings with page citations (click through to page text), risk tier and reasons, list of documents received/missing, and a draft credit memo.
**Every case goes to a human, whatever its tier** (D-012).

### Step 9 — Decision (M13)
`POST /applications/{id}/decision` with `APPROVED` or `REJECTED` (+ comments; mandatory from tier 3 by default).
Safety checks: must be an underwriter, not the person who created the application, deciding on the **current** analysis (not a stale one).
- **APPROVED → REFERRED_FOR_SANCTION:** passed underwriting; sent onward to the lender's sanction step.
- **REJECTED → REJECTED.**
Both are final; the application can't change afterwards.
→ Decision stored, final credit memo generated, audit event `DECISION_RECORDED`, webhook sent.

### Step 10 — Audit at any time (M14)
Every event above is in the **append-only, hash-chained audit ledger**. `GET /audit/verify` re-computes the chain and proves nothing was edited or deleted. Each decision is tied to the exact files (fingerprints), policy version, prompt versions and AI model used.

---

## 3. Status at each step
| Step | Application | Submission | Analysis run |
|---|---|---|---|
| 1 | DRAFT | — | — |
| 2 | DRAFT → SUBMITTED → PROCESSING | PENDING_UPLOAD → RECEIVED | — |
| 3–6 | PROCESSING | PROCESSING → PROCESSED (or FAILED → app FAILED) | — |
| 7 | PROCESSING → IN_REVIEW | PROCESSED | RUNNING → AWAITING_DECISION |
| 9 | IN_REVIEW → REFERRED_FOR_SANCTION or REJECTED | PROCESSED | COMPLETED |
| New upload during 3–8 | back to PROCESSING | old: SUPERSEDED, new: RECEIVED… | old: SUPERSEDED, new run starts |

---

## 4. What runs where (infrastructure)

### 4.1 Required
| Component | What it is | What LoanLens stores/does there | Local dev | Production |
|---|---|---|---|---|
| **PostgreSQL 15+** — *the only database* | Relational database (with the `pgcrypto` extension) | All application data: reviewers, policy profiles, applications, submissions, files, pages (incl. text), documents, transactions, classifications, metrics, findings, decisions, memos; the **audit ledger** (hash-chain trigger); **LangGraph checkpoints** (paused workflows) | Docker `db` service or a Neon free instance | Managed Postgres (AWS RDS, Neon, Azure, GCP) with backups |
| **Object storage** (S3-compatible) | File storage, not a database | Original uploaded PDFs and images, immutable | MinIO (Docker `minio` service) | AWS S3 (or any S3-compatible) |
| **Message broker for Celery** | Job queue | Background jobs: ingestion, workflow runs, resumes, webhooks | SQLite files (default, Windows-friendly) or Redis | **Redis** (managed, e.g. ElastiCache/Upstash) |
| **LLM provider** | External AI API | Page-type fallback, column mapping, transaction classification, **vision transcription**, AI review, memo wording | Any configured provider, or `mock` (no AI) | OpenAI / Anthropic / NVIDIA (vision-capable model needed for images) |
| **API server** | FastAPI app (`uvicorn app.main:app`) | Auth, validation, read models, enqueues jobs | `uv run uvicorn …` | Container(s) behind HTTPS proxy |
| **Worker(s)** | Celery (`celery -A app.worker.celery_app worker`) | Runs ingestion and workflows | `--pool=solo` on Windows | 1+ containers, scale with load |

### 4.2 Optional
| Component | Purpose | Notes |
|---|---|---|
| **MLflow** (its own small store, SQLite or Postgres) | Evaluation runs, prompt-version experiments | Off unless `MLFLOW_TRACKING_URI` set |
| **LangSmith** (SaaS) | LLM tracing | Off by default — traces contain document text (D-026); synthetic data only |
| Redis as Celery **result backend** | Task results | Not needed for correctness; status lives in Postgres |

### 4.3 Not needed
- **No vector database** — LoanLens doesn't do semantic search/RAG; it extracts structured data.
- **No second relational database** — one Postgres holds app data, audit ledger and workflow checkpoints (separate tables).
- **No dedicated OCR service** — images are read by the LLM's vision model (D-032).

### 4.4 Picture
```
 Intake / Underwriter / Admin
            │ HTTPS (X-API-Key)
            ▼
     ┌─────────────┐   presigned upload    ┌──────────────────┐
     │  FastAPI    │ ◄───────────────────► │ S3 / MinIO       │ (original files)
     │  (API)      │                       └──────────────────┘
     └──────┬──────┘                                ▲
            │ jobs                                  │ download
            ▼                                       │
     ┌─────────────┐  Redis / SQLite broker  ┌──────┴───────────┐      ┌──────────────┐
     │  Broker     │ ─────────────────────►  │ Celery worker(s) │ ───► │ LLM provider │
     └─────────────┘                         └──────┬───────────┘      └──────────────┘
                                                    │
            ┌───────────────────────────────────────┘
            ▼
     ┌──────────────────────────────────────────────┐
     │ PostgreSQL: app tables · audit ledger ·       │
     │             LangGraph checkpoints            │
     └──────────────────────────────────────────────┘
            │
            └──► Webhook to lender's sanction system (optional)
```
