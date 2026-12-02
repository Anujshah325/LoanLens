# CURRENT_STATE.md — What the Code Does Today

> Verified against the code on **2026-12-01** after Phase 0 (P0-01…P0-09). Commit `e8b31f1` plus uncommitted working-tree changes. Test baseline: **197 passed, 1 skipped, 1 warning** (`uv run pytest`). The skip is the real-Postgres test, which needs `TEST_DATABASE_URL`.
> The app is still the **legacy pipeline**, hardened with the Phase-0 foundation: Alembic, a reviewer identity system with roles, the v2 audit ledger, mandatory human review and background workflows. The LoanLens target modules (applications, submissions, splitter, extractors, engines) start in Phase 1. Update this file whenever behaviour changes (R-24.5). For the target design see [ARCHITECTURE.md](ARCHITECTURE.md).

---

## 1. Summary
A FastAPI service with Phase-0 foundations in place:
- **Ingestion (legacy):** one PDF per upload, parsed by pdfplumber in a Celery task.
- **Analysis (legacy graph, hardened):**
  - a LangGraph workflow (Cross-Examiner → Proposal Generator → deterministic risk tier) runs **in a Celery task**;
  - **every** run pauses at `human_gate`, whatever its tier;
  - an underwriter resumes the run with APPROVED or REJECTED.
- **Identity:** per-reviewer API keys with roles `ADMIN`, `UNDERWRITER`, `INTAKE` (table `reviewers`).
- **Audit:** append-only, hash-chained `audit_events` (v2). The legacy `strict_audit_ledger` is still written on resume until P1-14.

Still legacy: identity of the borrower is a free-text `borrower_id`. There is no loan application, no declared figures, no document splitting and no policy profiles yet (Phase 1).

## 2. File inventory
| File | Role today | Target module |
|---|---|---|
| `app/main.py` | App, lifespan, middleware, `/health`, `/ready`. Lifespan order: cleanup → S3 check → `init_db` (connectivity `SELECT 1` only) → admin bootstrap (separate step, logs an explicit error if it fails) → shared checkpointer in `app.state.checkpointer`. `MemorySaver` fallback only in `dev`/`test`; otherwise startup fails. | M01 |
| `app/worker.py` | Celery app; `process_document_task` (legacy ingestion); `loanlens.workflow.run_legacy` = `run_workflow_task` (runs the graph with a per-worker-process checkpointer) | M04/M12 |
| `app/api/routes.py` | Legacy endpoints (documents, workflows, legacy audit) with role checks; `get_checkpointer` returns the shared one | M03/M04/M12/M14 |
| `app/api/routers/admin.py` | Reviewer administration (M02) | M02 |
| `app/api/routers/audit.py` | v2 audit endpoints (verify chain, per-application events) | M14 |
| `app/api/deps.py` | `get_current_reviewer`, `require_role(...)` | M02 |
| `app/api/errors.py` | Error envelope handlers (`LoanLensError`, validation, rate limit, HTTP, catch-all) | M01 |
| `app/core/config.py` | `Settings` with validation of `APP_ENV` and `LLM_PROVIDER` (`model_validator`), DB URL builders, `llm_identity()` | M01 |
| `app/core/database.py` | Engine/session; legacy ORM models `DocumentEvidence`, `StrictAuditLedger`; `init_db()` = connectivity check only (no DDL); `get_document_evidence` returns newest **COMPLETED** row | M01 |
| `app/core/errors.py` | `LoanLensError` hierarchy, one subclass per API error code | M01 |
| `app/core/storage.py` | boto3 client, bucket check, presigned POST, download, `check_storage_ready` | M04 |
| `app/core/middleware.py`, `logging.py`, `rate_limit.py`, `cleanup.py` | Request ID, JSON logs, slowapi limiter, stale-upload cleanup | M01 |
| `app/engine/catalogue.py`, `app/engine/policy.py` | M08/M09 catalogues; policy schema, rule conditions and `evaluate_tier` (pure). The legacy graph still uses its own `run_risk_tiering` until P1-11 | M11 |
| `app/services/policy_service.py`, `app/api/routers/policies.py`, `policies/profiles/*.yaml` | Load + validate profiles at startup (invalid → startup fails), snapshot to `policy_profiles` with hash/version rules + `POLICY_PROFILE_LOADED` audit; read endpoints; 2 example profiles | M11 |
| `app/domain/enums.py` | Target enums (`ReviewerRole`, `ApplicationStatus`, `DocumentType`, `AuditEventType`, …) | domain |
| `app/repositories/reviewers_repo.py` | `Reviewer` ORM model + SQL | M02 |
| `app/repositories/audit_repo.py` | `AuditEvent` ORM model + SQL | M14 |
| `app/services/reviewer_service.py` | Key generation/hashing, authenticate, create/rotate/deactivate, bootstrap, segregation-of-duties check | M02 |
| `app/services/audit_service.py` | v2: canonical JSON, `append_event`, `verify_events_chain`, application audit. Legacy `AuditService` kept until P1-14 | M14 |
| `app/services/llm.py` | `build_llm`/`get_llm` (lazy, cached), `llm_identity`, `llm_retry` | M12 |
| `app/services/workflow.py` | Legacy graph (nodes, risk tiering); uses `app/services/llm.py`. `route_proposal` still exists but is no longer wired into the graph | M12/M07/M11 |
| `app/services/workflow_service.py` | `enqueue_start` (API side, returns 202 metadata), `start` (worker side), `get_pending_proposal`, `resume` (legacy row + v2 `DECISION_RECORDED`), webhook | M12/M13 |
| `app/services/document_service.py`, `parser.py`, `prompts.py` | Legacy ingestion, parser, prompts (`PROMPT_VERSION = "v4.0.0"`) | M04/M05/M06 (to be replaced) |
| `app/models/schemas.py` | Legacy Pydantic models (`FinancialEvidence`, `IdentifiedAnomalies`, `ProposedDiff`, request models) | domain |
| `migrations/` + `alembic.ini` | Alembic: `20261201_1820` legacy baseline → `20261201_1835` `audit_events` → `20261201_1845` `reviewers` (head) | M01 |
| `.env.example` | Every setting with fake values | M01 |
| `scripts/generate_mock_pdf.py` | Annual-report PDF generator; needs reportlab, which is **not** a dependency (BUG-16) | M16 (to be replaced) |
| `scripts/test_db.py`, `scripts/test_nvidia.py` | Manual connectivity scripts | — |
| `tests/unit/*`, `tests/integration/*` | 197 offline tests + `test_audit_postgres.py` (real Postgres, skipped without `TEST_DATABASE_URL`) | — |
| `Dockerfile`, `docker-compose.yml` | Multi-stage image (`uv sync --no-dev`); compose `api`, `db`, `redis`, `celery_worker`, `minio` with `depends_on`, Redis/MinIO env | M01 |
| `pyproject.toml` | Deps (dev group: pytest, pytest-asyncio, ruff); `[tool.pytest.ini_options]` (asyncio auto, `postgres` marker); Ruff config. (`pytest.ini` was removed in P0-08.) | M01 |

## 3. Current endpoints
Base `/api/v1` except `/health` and `/ready`. Auth: `X-API-Key` → reviewer (M02). Errors use the standard envelope (API_SPEC §3).

| Method | Path | Roles | Limit | Behaviour |
|---|---|---|---|---|
| GET | `/health` | public | — | Liveness only: `{"status":"ok","version"}` |
| GET | `/ready` | public | — | DB + storage + checkpointer type; 503 if DB or storage down |
| POST | `/documents/presigned-url` | ADMIN, INTAKE | 10/min | Legacy: insert `document_evidence` PROCESSING row; presigned POST |
| POST | `/documents/upload-local` | ADMIN, INTAKE | 10/min | Legacy: save to `uploads/`, enqueue ingestion |
| POST | `/documents/{document_id}/process` | ADMIN, INTAKE | 10/min | Legacy: enqueue ingestion |
| GET | `/documents/{document_id}/status` | any authenticated | — | Legacy status row |
| POST | `/workflows/start` | ADMIN, UNDERWRITER | 5/min | Checks COMPLETED evidence exists, enqueues `run_workflow_task`, returns **202** `{status:"accepted", thread_id}` |
| GET | `/workflows/{thread_id}/pending-proposal` | ADMIN, UNDERWRITER | 30/min | `pending` (not started yet — also returned for unknown thread ids), `pending_review` (paused at human gate), or `completed` |
| POST | `/workflows/{thread_id}/resume` | UNDERWRITER | 10/min | Resume with APPROVED/REJECTED; writes legacy ledger row + v2 `DECISION_RECORDED` with the real reviewer id |
| GET | `/audit/ledger/{borrower_id}` | ADMIN, UNDERWRITER | — | Legacy ledger rows |
| GET | `/audit/verify/{borrower_id}` | ADMIN, UNDERWRITER | 10/min | Legacy verifier (still has BUG-01/02 behaviour; read-only, retired in P1-14) |
| GET | `/audit/verify` | ADMIN, UNDERWRITER | 10/min | v2 global chain verification |
| GET | `/applications/{id}/audit` | ADMIN, UNDERWRITER | 120/min | v2 events for an application (UUID). Legacy resume writes `application_id = null` until M03 exists |
| GET | `/applications/{id}/audit/verify` | ADMIN, UNDERWRITER | 10/min | Verify chain up to that application's last event |
| POST | `/admin/reviewers` | ADMIN | 10/min | Create reviewer; API key shown once |
| GET | `/admin/reviewers` | ADMIN | 120/min | List (keyset pagination; no keys) |
| POST | `/admin/reviewers/{id}/rotate-key` | ADMIN | 10/min | New key shown once; old key invalid immediately |
| POST | `/admin/reviewers/{id}/deactivate` | ADMIN | 10/min | Last active ADMIN is protected |
| GET | `/policies` | any authenticated | 120/min | Active policy profiles (key, version, name, ticket/tenure ranges, required documents) |
| GET | `/policies/{profile_key}` | any authenticated | 120/min | Full content + hash; `?version=`; unknown → 404 |

## 4. Current ingestion (legacy, unchanged in Phase 0)
`process_document_task(document_id, borrower_id, document_type, s3_key)`: download (if S3) → size <= 20 MB → magic bytes `%PDF-` → SHA-256 → `parse_financial_evidence` → `structured_data` JSON-safe → status `COMPLETED`; `ValueError` → `FAILED: <msg>`, other errors → `FAILED`.
Parser: <=3 pages: layout text into `extracted_entities.full_markdown`, regex for first "revenue"/"expenses" amounts, `net_income` if both truthy. >3 pages: chunk at pages whose first 500 chars contain `INCOME STATEMENT|BALANCE SHEET|CASH FLOW|NOTES TO|MANAGEMENT'S DISCUSSION`; chunk JSON files saved locally; `is_large_doc=True`.

## 5. Current workflow (legacy graph, hardened in P0-05/P0-06)
```
START → validate ─┬─ small doc  → cross_examiner ─────────────────────────┐
                  ├─ large doc  → Send×N map_cross_examiner → reduce ──────┤→ proposal_generator
                  └─ invalid    → risk_tiering (SYSTEM anomaly)            │
proposal_generator → risk_tiering → human_gate (interrupt) → execute → END
```
- **Every run passes `human_gate`** (D-012). There is no tier-based bypass. Only `interrupt()` is used, with no `interrupt_before` (D-022).
- Validation or LLM failures add a `SYSTEM` anomaly and force tier >= 3 (R-12).
- Runs in Celery (`run_workflow_task`). The API only enqueues the run.
- Risk tiering otherwise unchanged:
  - start at 1;
  - any anomaly → 3; CRITICAL → 4; HIGH/MEDIUM → 3;
  - any field change → 3; a changed field name containing `revenue|debt|income|credit|emi|loan` → 4;
  - still 1 but anomalies not None → 2.
- LLM from `app/services/llm.py` (temperature 0, lazy, cached, tenacity retries). `mock` returns `None`, and is allowed only in dev/test.
- `execute` still only logs field changes (BUG-04, replaced in Phase 1).
- MLflow nested runs tagged with `PROMPT_VERSION`; LangSmith only when `LANGCHAIN_TRACING_V2=true`.

## 6. Current audit ledgers
- **v2 `audit_events` (authoritative):**
  - global hash chain; the Postgres trigger assigns `seq`, `prev_hash` and `self_hash` under `pg_advisory_xact_lock`;
  - fields joined with `|`; the payload hash is computed in Python from canonical JSON (no floats);
  - UPDATE/DELETE blocked by a trigger;
  - the Python verifier mirrors the trigger exactly.

  Verified against real Postgres 15: concurrent inserts, tamper and delete detection. Events written today: `REVIEWER_CREATED`, `API_KEY_ROTATED`, `REVIEWER_DEACTIVATED`, `DECISION_RECORDED` (legacy resume).
- **Legacy `strict_audit_ledger`:** still written by `resume()` until P1-14. Its verifier has the old BUG-01/02 behaviour. Read-only legacy, do not rely on it (D-023).

## 7. Current configuration (env)
Full list with fake values in `.env.example`.
- **Required:** `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB`, `POSTGRES_HOST`, `POSTGRES_PORT`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_REGION`, `S3_BUCKET_NAME`. Also the API key for the chosen `LLM_PROVIDER`, when `APP_ENV` is not dev/test.
- **Optional (default):**
  - Application: `APP_ENV` (`dev`; one of dev/test/staging/prod), `APP_VERSION` (`1.1.0`), `STARTUP_DB_TIMEOUT_SECONDS` (15)
  - Access: `BOOTSTRAP_ADMIN_API_KEY` (none, >= 32 chars), `ADMIN_API_KEY` (none; legacy, unused, kept until P1-14), `ALLOWED_ORIGINS` (`""`)
  - Storage and database: `UPLOAD_RETENTION_DAYS` (90), `POSTGRES_SSL` (none), `S3_ENDPOINT_URL`
  - LLM: `LLM_PROVIDER` (`openai`; one of openai/anthropic/nvidia/mock; mock only in dev/test), `OPENAI_API_KEY`, `OPENAI_MODEL` (`gpt-4o`), `ANTHROPIC_API_KEY`, `ANTHROPIC_MODEL` (`claude-sonnet-5-5`), `NVIDIA_API_KEY`, `NVIDIA_MODEL` (`z-ai/glm-5.2`), `LLM_TIMEOUT_SECONDS` (120), `LLM_MAX_RETRIES` (3)
  - Tracing and logs: `LANGCHAIN_TRACING_V2` (**`false`**, D-026), `LANGCHAIN_API_KEY`, `LANGCHAIN_PROJECT` (`governance-ai-pipeline`), `MLFLOW_TRACKING_URI` (`http://127.0.0.1:5000`), `HF_HOME`, `TORCH_HOME`, `LOG_FORMAT` (`json`), `LOG_LEVEL` (`INFO`)
  - Celery: `CELERY_BROKER_URL` (`sqla+sqlite:///celery_broker.sqlite`), `CELERY_RESULT_BACKEND` (`db+sqlite:///celery_backend.sqlite`)
- Policy: `POLICY_PROFILES_DIR` (`policies/profiles`). `POSTGRES_SSL` now also applies to the LangGraph checkpointer URL (default `require`, D-035).
- **Not yet implemented** (planned in M01 §5): `MAX_FILE_*`, vision, splitter, classifier, review and webhook settings.

## 8. Environment quirks (keep these)
- Python 3.13 on Windows can hang in `platform` WMI queries. `app/main.py` and `app/worker.py` monkeypatch `platform.uname/system/machine/win32_ver`; `.venv/Lib/site-packages/sitecustomize.py` also exists (per README) to patch all processes. Don't remove.
- `asyncio.WindowsSelectorEventLoopPolicy()` is required for psycopg async on Windows (set in `main.py`, `worker.py`, integration tests).
- Celery on Windows: `--pool=solo`.
- Checkpointer pool uses short `max_idle`/`max_lifetime` and keepalives because Neon drops idle connections.

## 9. Running today
```bash
uv sync
uv run alembic upgrade head          # required: startup no longer creates tables
uv run uvicorn app.main:app --reload
uv run celery -A app.worker.celery_app worker --loglevel=info --pool=solo
uv run pytest
```

## 10. Known bugs and gaps
Status values: `OPEN`, `FIXED (task)`, `OBSOLETE (replaced by target design)`.

| ID | Area | Problem | Effect | Planned fix |
|---|---|---|---|---|
| BUG-01 | Audit | Python verifier omits `file_checksum` and `document_id` that the trigger hashes | Real ledgers always report `chain_intact=false` | FIXED (P0-02 v2 ledger; legacy table read-only) |
| BUG-02 | Audit | Trigger chains globally; verifier walks per borrower | `chain_ok` fails whenever >1 borrower exists | FIXED (P0-02) |
| BUG-03 | LLM | `LLM_PROVIDER=gemini` accepted but not implemented → silent mock mode | Empty analyses with only a warning | FIXED (P0-04, D-020) |
| BUG-04 | Workflow | `execute` only logs; API says "Transaction Committed" | Misleading | P1 decision flow (M13) — OBSOLETE once replaced |
| BUG-05 | Workflow | Validation failure doesn't stop the graph; router may return `"error"`, which is not a registered path | Unhandled error / confusing state | FIXED (P0-05) |
| BUG-06 | Workflow | Large-doc path: proposal generator reads empty `full_markdown`; revenue/expenses None | Weak proposals for big PDFs | OBSOLETE with M05/M06 |
| BUG-07 | Workflow | LLM failure → `identified_anomalies=None` → tier 1 → auto-execute | Violates fail-to-human principle | FIXED (P0-05) |
| BUG-08 | API | `/workflows/start` runs the whole LLM pipeline inside the HTTP request | Timeouts, blocked workers | FIXED (P0-06) |
| BUG-09 | Data | Evidence lookup takes newest row regardless of status | Can analyse PROCESSING/FAILED rows with null data | FIXED (P0-06) |
| BUG-10 | Auth | One shared API key; reviewer id always `"admin_user"` | Audit can't identify people | FIXED (P0-03 M02 `reviewers` + `get_current_reviewer`) |
| BUG-11 | Storage | Chunk files local in `uploads/chunks/`; cleanup ignores subdirectories | Disk growth; multi-host workers can't share | OBSOLETE with M05/M06 |
| BUG-12 | Deploy | Compose: `api` has no `depends_on`; `celery_worker` doesn't mount `uploads/`; Celery defaults to SQLite | Local-upload path broken in compose | FIXED (P0-09) |
| BUG-13 | Parsing | Regex takes first "revenue"/"expenses" hit; `net_income` skipped if a value is 0; hard-coded `>3` pages threshold | Unreliable figures | OBSOLETE with M06 |
| BUG-14 | Perf | New checkpointer connection pool per request | Inefficient | FIXED (P0-06) |
| BUG-15 | Docs | `.env.example` missing though README references it | Onboarding friction | FIXED (P0-09) |
| BUG-16 | Deps | `scripts/generate_mock_pdf.py` imports reportlab, which is not in `pyproject.toml`/`uv.lock` | Script fails on a fresh env | FIXED (P1-02 `reportlab` dev dep + `synth/`) |
| BUG-17 | Audit | Hash input concatenated without separators | Ambiguous inputs could collide (`"ab"+"c"` = `"a"+"bc"`) | FIXED (P0-02) |
| BUG-18 | Config | `ANTHROPIC_MODEL` default is an outdated model id | Stale default | FIXED (P0-04) |
| BUG-19 | Workflow | `interrupt_before=["human_gate"]` combined with `interrupt()` in the node; resume semantics of this combination not verified | Possible double pause / ignored resume value | FIXED (P0-05, D-022) |
| BUG-20 | Tests | Audit tests use mocked records, never the real trigger | BUG-01 went unnoticed | FIXED (P0-02 `test_audit_postgres.py`) |
| BUG-21 | Deps | `pytest`/`pytest-asyncio` are runtime dependencies instead of dev dependencies | Bigger production image | FIXED (P0-08) |
