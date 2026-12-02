# ARCHITECTURE.md — Target System Design

> This describes the **target** LoanLens architecture. For what exists today, see [CURRENT_STATE.md](CURRENT_STATE.md). For table and endpoint details, see [DATA_MODEL.md](DATA_MODEL.md) and [API_SPEC.md](API_SPEC.md).

---

## 1. Components (deployment view)
```
                ┌────────────────────────────┐
 Intake system ─┤                            │──► S3 / MinIO  (submission PDFs, chunk artefacts)
 Underwriter ───┤   FastAPI  (app.main)      │
 Admin ─────────┤   /api/v1  + /health       │──► PostgreSQL  (app tables, audit ledger,
                │                            │                 LangGraph checkpoints)
                └──────────┬─────────────────┘
                           │ enqueue (Celery)
                           ▼
                ┌────────────────────────────┐
                │  Celery worker(s)          │──► LLM provider (OpenAI / Anthropic / NVIDIA)
                │  - ingestion pipeline      │──► S3, PostgreSQL
                │  - workflow runner         │
                └──────────┬─────────────────┘
                           │ traces/metrics
                           ▼
                 LangSmith (optional) · MLflow (optional)
Broker/result backend: Redis in docker-compose; SQLite files for local Windows dev.
Webhook (optional): LoanLens → lender's system on status changes.
```
| Component | Tech | Responsibility |
|---|---|---|
| API | FastAPI, Uvicorn | Auth, validation, read models, enqueue work, record decisions |
| Worker | Celery | Ingestion (validate, split, extract) and running the LangGraph workflow |
| Database | PostgreSQL 15+ | All state; audit ledger with hash-chain trigger; LangGraph checkpointer tables |
| Object storage | S3 or MinIO | Original submission PDFs (immutable, keyed by submission id) |
| LLM | LangChain chat models | Page-type fallback, column mapping fallback, transaction classification, AI review, memo wording |
| Observability | JSON logs, LangSmith, MLflow | Tracing, prompt-version experiments, evaluation results |

## 2. Layered code architecture
```
┌──────────────────────────────────────────────────────────────┐
│ app/api        HTTP: routers, request/response models, deps  │
├──────────────────────────────────────────────────────────────┤
│ app/tasks      Celery entry points (thin)                    │
├──────────────────────────────────────────────────────────────┤
│ app/services   Orchestration, workflow graph, LLM agents,    │
│                audit service, memo                           │
├───────────────┬───────────────┬──────────────┬───────────────┤
│ app/splitter  │ app/extractors│ app/engine   │ app/prompts   │
│ (M05)         │ (M06)         │ (M08,M09,M11)│               │
├───────────────┴───────────────┴──────────────┴───────────────┤
│ app/repositories   SQL only                                  │
├──────────────────────────────────────────────────────────────┤
│ app/domain   Pydantic models + enums (pure)                  │
│ app/core     config, db engine, storage, logging, errors,    │
│              security, middleware                            │
└──────────────────────────────────────────────────────────────┘
```
Import rules are in [CODING_STANDARDS.md](CODING_STANDARDS.md) §2. The key one: **`engine/` and `domain/` are pure** (no I/O), so all credit logic is deterministic and testable.

## 3. End-to-end pipeline
### 3.1 Sequence
```
INTAKE                         API                         WORKER                          DB / S3
  │ POST /applications  ─────►  create DRAFT ───────────────────────────────────────────► loan_applications
  │ POST .../submissions  ──────►  open submission vN (PENDING_UPLOAD) [carry forward files] ► submissions
  │ POST .../files/presigned-url (×n: combined PDF unlabelled, or one file per document
  │      with declared_doc_type; PDF/JPEG/PNG) ──► submission_files rows ─────────────► submission_files
  │ (upload each file to S3 directly) ─────────────────────────────────────────────────► S3
  │ POST .../submissions/{id}/complete ► mark RECEIVED, supersede old, app →PROCESSING
  │                                   enqueue loanlens.ingestion.process_submission ──►
  │                                                            per file: download, validate, checksum
  │                                                            set_checksum → audit SUBMISSION_RECEIVED
  │                                                            M05 read pages (PDF text / AI vision for images)
  │                                                            M05 split unlabelled files, verify labelled files
  │                                                                 → pages, documents, manifest
  │                                                            M06 extract per document → transactions,
  │                                                                 doc-specific tables
  │                                                            submission PROCESSED
  │                                                            enqueue loanlens.workflow.run_analysis ──►
  │                                                            create analysis_run (thread_id)
  │                                                            LangGraph: classify → metrics → reconcile
  │                                                              → ai_review → policy → human_gate (pause)
  │                                                            app IN_REVIEW, audit ANALYSIS_COMPLETED
UNDERWRITER
  │ GET /applications/{id}/review  ► review package
  │ POST /applications/{id}/decision {APPROVED|REJECTED}
  │                                   validate role + state, enqueue loanlens.workflow.resume ──►
  │                                                            LangGraph resume → record_decision
  │                                                            app REFERRED_FOR_SANCTION | REJECTED
  │                                                            decision row, memo, audit DECISION_RECORDED
  │                                                            webhook (optional)
```

### 3.2 Why this split (D-021)
- **Ingestion is deterministic** (no LLM except bounded fallbacks) and retryable per submission, so it runs as plain Celery tasks.
- **Analysis involves AI and a human pause**, so it runs as a LangGraph graph with a Postgres checkpointer; the run can pause for days and resume from any worker.
- **Decision recording** is a graph step so that the decision, memo and audit event happen in one controlled place.

### 3.3 Workflow graph (M12)
```
START → load_context → classify_transactions → compute_metrics → reconcile
      → ai_review → evaluate_policy → human_gate (interrupt) → record_decision → END
```
- Every application passes `human_gate` (D-012).
- Any node failure is captured as a finding (`FND_SYS_*`) and raises the tier floor to 3; the graph continues to `human_gate` (R-12). Only infrastructure failures (DB down) stop the run, which then goes to `FAILED` and can be retried.

### 3.4 State machines (authoritative definitions in DATA_MODEL.md §3)
Application: `DRAFT → SUBMITTED → PROCESSING → IN_REVIEW → REFERRED_FOR_SANCTION | REJECTED`; `FAILED` from SUBMITTED/PROCESSING (retryable back to PROCESSING).
Submission: `PENDING_UPLOAD → RECEIVED → PROCESSING → PROCESSED | FAILED`; any non-final → `SUPERSEDED` when a newer submission arrives.
Analysis run: `RUNNING → AWAITING_DECISION → COMPLETED`; `FAILED`; `SUPERSEDED`.

## 4. Module map
| ID | Module | Layer / location | Depends on |
|---|---|---|---|
| M01 | Platform Core | `app/core`, `app/main.py` | — |
| M02 | Identity & Access | `app/api/deps.py`, `services/reviewer_service.py`, `repositories/reviewers_repo.py` | M01 |
| M03 | Loan Applications | `api/routers/applications.py`, `services/application_service.py` | M01, M02, M11 (profile lookup), M14 |
| M04 | Submission Intake & Storage | `api/routers/submissions.py`, `services/submission_service.py`, `tasks/ingestion.py`, `core/storage.py` | M01–M03, M05, M06, M14 |
| M05 | Document Splitter | `app/splitter/` | M01, LLM factory (fallback) |
| M06 | Extractors | `app/extractors/` | M05 output, LLM factory (column-map fallback) |
| M07 | Transaction Classifier | `services/classifier.py`, `prompts/classifier.py` | M06, LLM factory |
| M08 | Financial Engine | `engine/metrics.py` | M06/M07 data, M11 params |
| M09 | Reconciliation Engine | `engine/reconciliation.py` | M03 declared, M06, M08, M11 |
| M10 | AI Review Agent | `services/review_agent.py`, `prompts/review.py` | M06, M08, M09 |
| M11 | Policy Engine | `engine/policy.py`, `policies/profiles/*.yaml` | — (pure) |
| M12 | Workflow Orchestration | `services/workflow.py`, `tasks/workflow.py` | M07–M11, M13, M14 |
| M13 | Decisions & Credit Memo | `services/decision_service.py`, `services/memo.py` | M12, M14 |
| M14 | Audit Ledger | `services/audit_service.py`, DB trigger | M01 |
| M15 | Observability & Evaluation | `core/logging.py`, `eval/` | all |
| M16 | Synthetic Data Generator | `synth/` | domain enums only |

## 5. Data flow and storage
| Data | Stored in | Mutability |
|---|---|---|
| Original files (PDF/JPEG/PNG) | S3 key `submissions/{application_id}/files/{file_id}.{ext}` (carried-forward files reuse the key) | Immutable |
| Local working copy | `uploads/` on the worker (temp; deleted after processing) | Temporary |
| Page text/classification | `submission_pages` | Written once per submission |
| Documents/manifest | `documents` | Written once per submission |
| Transactions | `bank_transactions` | Category columns updated by M07 within the analysis run |
| Other extracted figures | `gst_filings`, `itr_filings`, `financial_statements`, `bureau_accounts`, `kyc_identities`, `existing_loans` | Written once per submission |
| Metrics, findings | `analysis_metrics`, `findings` (per analysis run) | Written once per run |
| Decision, memo | `decisions`, `credit_memos` | Immutable after write |
| Audit | `audit_events` | Append-only (trigger-enforced) |
| Workflow state | LangGraph checkpoint tables | Managed by LangGraph |

LangGraph state holds **IDs and small summaries only**, never full transaction lists or document text (keeps checkpoints small; data lives in tables).

## 6. LLM usage map
| Where | Purpose | Output | Guard |
|---|---|---|---|
| M05 | **Vision transcription** of images / scanned pages (D-032) | Verbatim page text + legibility | Verbatim-only contract; same deterministic validation as PDF text (running balance); `text_method=LLM_VISION`; finding `FND_DOC_VISION_TRANSCRIBED` |
| M05 | Page type for pages rules can't classify | `DocumentType` + confidence | Fixed enum; low confidence → `UNKNOWN` + finding |
| M06 | Map unknown bank table headers to standard columns | Column index mapping | Validated by running-balance check |
| M07 | Transaction category | Label from fixed set + confidence | Low confidence → `UNCLASSIFIED` |
| M10 | Qualitative red flags, explanations | Findings with citations, text only | Citations must resolve; no numbers |
| M13 | Memo narrative wording | Text referencing computed facts by key | Numbers inserted by code from metrics, not by LLM |

Provider is selected by `LLM_PROVIDER` (`openai`, `anthropic`, `nvidia`). Model ids come from settings. All calls: structured output, temperature 0, retries, version-tagged (CODING_STANDARDS §9).

## 7. Security architecture (MVP level; hardened in Phase 4)
- **Authentication:** per-reviewer API keys (`X-API-Key`), stored as SHA-256 hashes with a key prefix for lookup; constant-time comparison (M02).
- **Authorization:** role-based dependencies (`ADMIN`, `UNDERWRITER`, `INTAKE`); segregation of duties (D-024).
- **Transport:** HTTPS terminated at the reverse proxy in deployment; DB connections with `sslmode=require` for remote DBs.
- **Input safety:** PDF magic bytes, size and page limits; pdfplumber in the worker only; document text treated as untrusted in prompts (R-18).
- **Rate limiting:** slowapi per client IP (behind proxy, configure `X-Forwarded-For`).
- **Secrets:** environment only; `.env` git-ignored; never logged (R-16).
- **Audit:** append-only hash-chained ledger with verification endpoint (M14).
- **Privacy:** synthetic data only until P4-05 (encryption at rest for PII columns, retention/deletion policy, access logging, DPDP Act review, tracing content controls).
- **CORS:** off by default (`ALLOWED_ORIGINS` empty).

## 8. Configuration
All runtime configuration comes from environment variables via `app/core/config.py`. Full list with defaults: [M01](modules/M01_platform_core.md) §5. Policy profiles are files in `policies/profiles/` loaded and snapshotted into the DB at startup (M11).

## 9. Environments
| Env | DB | Broker | Storage | LLM | Notes |
|---|---|---|---|---|---|
| Local Windows dev | Local Docker Postgres or Neon | SQLite files (`sqla+sqlite`) | MinIO or local upload (`ENABLE_LOCAL_UPLOAD=true`) | Any or mock | Celery `--pool=solo` |
| docker-compose | `db` service | `redis` service | `minio` service | Any | Set `CELERY_*` to Redis and `S3_ENDPOINT_URL` to MinIO |
| Test (pytest) | Mocked; optional real PG via `TEST_DATABASE_URL` | Not used | Mocked | Mock mode | Offline |

## 10. Technology decisions summary
FastAPI + Pydantic v2 · SQLAlchemy 2.0 async (psycopg 3) · Alembic · LangGraph (+ `langgraph-checkpoint-postgres`) · LangChain provider packages · Celery · Redis/SQLite broker · PostgreSQL + pgcrypto · boto3 · pdfplumber · tenacity · slowapi · python-json-logger · MLflow · LangSmith · pytest · Ruff · uv. Rationale: D-018.
