# CURRENT_STATE.md — What the Code Does Today

> Verified against the code on **2026-12-06** after **Phase 1 completion** (`P0-01`…`P0-09`, `P1-01`…`P1-15`, `FQ-1`, `D-061`). Branch `dev`. Test baseline: **633 passed, 33 skipped** offline (2026-12-08, after EV-07 + edge-case pass D-072) (`uv run pytest -q`) plus real-Postgres `@pytest.mark.postgres` integration verification and Chrome UI captures (`eval/screenshots/`). Update this file whenever behaviour changes (R-24.5). For the full multi-phase target design see [ARCHITECTURE.md](ARCHITECTURE.md).

---

## 1. Summary
LoanLens Phase 1 MVP is complete end to end, with all legacy Phase-0 application routes, parsers, and workflows retired (`P1-14`):
- **Identity & RBAC (`reviewers`):** Per-reviewer HMAC-SHA256 API keys (`ll_` prefix) with roles `ADMIN`, `UNDERWRITER`, `INTAKE`, one-time provisioning/rotation, last-admin deactivation guard, `GET /api/v1/auth/me`, and strict segregation of duties (D-024).
- **Loan Applications & Policy Profiles:** Immutable YAML policy profiles (`policies/profiles/*.yaml`) validated and snapshotted to `policy_profiles` at startup; DRAFT applications validated against active policy bounds and PAN/GSTIN consistency; state transitions protected by `SELECT … FOR UPDATE`.
- **Submission Intake & Ingestion (`M04`–`M06`, `P1-15`):** Dual-mode submissions (combined PDF, labelled files, or mixed) via presigned S3 POST (`ENABLE_LOCAL_UPLOAD=false` default) or dev multipart stream; carry-forward and version superseding (D-013/D-014); Pillow validation + EXIF normalization + LLM Vision transcription (`app/splitter/vision.py`) for PNG/JPEG images and image-only PDF pages; rule + LLM fallback splitting and label verification; deterministic word-position/ruled-fallback bank statement extraction (`Decimal`, running-balance checks, overlap dedup).
- **Analysis Workflow & Human Gate (`M07`–`M13`):** Background Celery tasks (`app/tasks/ingestion.py`, `app/tasks/workflow.py`) driving LangGraph v2 (`app/services/analysis_graph.py`) with `AsyncPostgresSaver` checkpointer: transaction classification -> deterministic `Decimal` bank metrics -> rule reconciliation with resolvable page/transaction/field citations -> deterministic risk tiering -> Draft Markdown Credit Memo -> mandatory `human_gate` interrupt -> Underwriter decision (`202`) -> Final Markdown Credit Memo (`content_hash`) + signed webhooks.
- **Audit Ledger (`audit_events` v2):** Append-only, globally hash-chained PostgreSQL ledger assigned under `pg_advisory_xact_lock`, immutable via triggers, with range verification and per-application timelines. Legacy `document_evidence` and `strict_audit_ledger` tables remain read-only in baseline schema per D-023 with no active runtime endpoints.

---

## 2. File inventory
| File | Role today | Module |
|---|---|---|
| `app/main.py` | FastAPI app (`LoanLens API`), lifespan (cleanup -> S3 readiness -> DB `SELECT 1` + Alembic check -> policy profile sync -> bootstrap admin -> `AsyncPostgresSaver` pool, `MemorySaver` fallback restricted to `dev`/`test`), middleware (`RequestIDMiddleware` -> `SlowAPIMiddleware` -> `CORSMiddleware`), `/health`, `/ready` | M01 |
| `app/worker.py` | Celery app `loanlens_worker` (`include=["app.tasks.ingestion", "app.tasks.workflow", "app.tasks.webhooks"]`), persistent daemon asyncio event loop with Windows `SelectorEventLoop` & `platform` WMI bypass, per-worker `AsyncPostgresSaver` | M04/M12/M13 |
| `app/core/task_names.py` | Shared Celery task names (`loanlens.ingestion.process_submission`, `loanlens.workflow.run_analysis`, `loanlens.workflow.resume_analysis`, `loanlens.webhooks.deliver`) | M04/M12/M13 |
| `app/core/{config,database,errors,logging,middleware,rate_limit,storage,cleanup}.py` | Pydantic `Settings` (`llm_identity()`, `vision_model_id()`), async SQLAlchemy engine/session + baseline legacy ORM definitions (`DocumentEvidence`, `StrictAuditLedger` kept per D-023), `LoanLensError` hierarchy, JSON logger, `RequestIDMiddleware`, `slowapi` limiter, S3 client + `generate_presigned_upload`/`head_object`/`put_object`/`download_to`, startup upload cleanup | M01/M04 |
| `app/domain/{enums,models}.py` | Target domain enums and pure Pydantic models (`Decimal` money/ratio fields) | domain |
| `app/api/{deps,errors}.py` | `get_current_reviewer`, `require_role(...)`, standard error envelope handlers | M01/M02 |
| `app/api/routers/{admin,auth,policies,applications,submissions,reviews,audit}.py` | REST routers mounted under `/api/v1` | M02/M03/M04/M11/M13/M14 |
| `app/repositories/{reviewers,audit,policies,applications,submissions,documents,transactions,analysis,decisions}_repo.py` | SQLAlchemy ORM models and idempotent async queries / cursor pagination | M02–M14 |
| `app/services/{reviewer,audit,policy,application,submission,ingestion,document_pipeline}_service.py` & `app/services/document_pipeline.py` | Core domain services: API key auth/rotation, canonical JSON audit hashing & chain verify, policy sync/versioning, application FSM, presigned submission/superseding, ingestion orchestration, `SplitterPipeline` persistence | M02–M06/M11/M14 |
| `app/splitter/{types,page_text,vision,rules,llm_fallback,grouping,verify,split}.py` | M05 pipeline: PDF text layer + image/scanned-page Pillow normalization & NIM/OpenAI/Anthropic multimodal transcription with checksum+page+prompt cache -> weighted signal rules -> batched LLM fallback -> smoothing & per-file grouping -> label verification & dedup -> manifest | M05 |
| `app/extractors/{__init__,common,bank_tables,bank_statement}.py` | M06 `EXTRACTORS` registry + bank statement extractor (word-position & ruled fallback, synonym + masked LLM column mapper, running-balance verification, swap/newest-first detection, statement overlap dedup). Other types `SKIPPED` (`no_extractor_yet`) until Phase 2–3 | M06 |
| `app/services/{llm,classifier,metrics_service,reconciliation_service,analysis_graph,analysis_service,memo,review_package,decision_service,webhooks}.py` | LLM factory (`nvidia` via `ChatOpenAI` + `enable_thinking=False`, `openai`, `anthropic`, `mock` dev/test only), M07 classifier, M08/M09 DB adapters, LangGraph v2 (`load_context` -> `classify_transactions` -> `compute_metrics` -> `reconcile` -> `ai_review` [stub] -> `evaluate_policy` -> `human_gate` -> `record_decision`), Draft/Final Markdown memo renderer, Review Package payload builder, SoD decision validator, signed webhook sender | M07–M13 |
| `app/engine/{catalogue,inputs,metrics,emi,patterns,reconciliation,finding_templates,policy}.py` | Pure deterministic `Decimal` calculation engines, EMI/pattern detectors, reconciliation rules with citations, neutral finding templates, strict YAML policy evaluator & tier rules | M08/M09/M11 |
| `app/prompts/{splitter,column_mapper,classifier,vision}.py` | Versioned prompt templates (`PROMPT_VERSION`) wrapping untrusted text/images per R-18 | M05–M07 |
| `app/tasks/{ingestion,workflow,webhooks}.py` | Celery task wrappers with explicit retry schedules and dead-letter handling | M04/M12/M13 |
| `migrations/` + `alembic.ini` | Alembic revisions (`20261201_1820` -> `20261201_1835` -> `20261201_1845` -> `20261201_2255` -> `20261202_0900` head) respecting CLI `sqlalchemy.url` overrides | M01 |
| `synth/` | Deterministic M16 generator (text PDFs + `--images-ratio` degraded PNG/JPEG & image-only PDFs, 6 layouts L1–L6, 9 Phase-1 personas) | M16 |
| `eval/` | M15 evaluation harness (`eval.run`, `metrics.py`, `report.py`), dataset checksum check (`dataset_integrity.py`), 95% intervals (`stats.py`), ₹ cost from token usage (`cost.py` + `pricing.yaml`), saved Markdown/JSON reports (`eval/reports/`) and Playwright UI screenshots (`eval/screenshots/`) | M15 |
| `tests/{unit,integration}/` | Offline unit + mocked API suite and real-Postgres `@pytest.mark.postgres` suite (incl. `test_phase1_e2e.py`) | — |
| `Dockerfile`, `docker-compose.yml`, `.env.example`, `pyproject.toml` | Multi-stage image (`--no-dev`), local compose stack (`db`, `redis`, `minio`, `api`, `celery_worker`), canonical env template, deps (`pillow`, `reportlab` dev, `ruff` dev) | M01 |

---

## 3. Current endpoints
Base path `/api/v1` except `/health` and `/ready`. Auth: `X-API-Key` -> reviewer (`reviewers`). Errors use the standard `LoanLensError` envelope (`code`, `message`, `details`, `request_id`).

| Method | Path | Roles | Limit | Behaviour |
|---|---|---|---|---|
| GET | `/health` | public | — | Liveness only: `{"status":"ok","version"}` |
| GET | `/ready` | public | — | DB + S3 storage + checkpointer type; `503` if DB or storage unreachable |
| GET | `/auth/me` | any authenticated | `120/min` | Caller's public reviewer profile (`serialize_reviewer`, no secrets) |
| GET | `/auth/dev-mode` | public | `120/min` | Reports `{"dev_quick_login": ENABLE_DEV_LOGIN and APP_ENV == "dev"}` for UI dev launcher discovery (D-062) |
| POST | `/auth/dev-login` | public (`ENABLE_DEV_LOGIN=true` **and** `APP_ENV == "dev"`, else `404`; D-062) | `RATE_LIMIT_DEV_LOGIN` (`10/min`) | Re-uses the role's still-valid key issued by this process, so several tabs share a role (D-064); otherwise issues a fresh ephemeral `ll_` key for a chosen `ReviewerRole` (`dev-intake`/`dev-underwriter`/`dev-admin`) with `REVIEWER_CREATED`/`API_KEY_ROTATED` audit |
| POST | `/admin/reviewers` | ADMIN | `10/min` | Create reviewer; raw one-time `ll_` key returned once |
| GET | `/admin/reviewers` | ADMIN | `120/min` | Keyset-paginated list (no key material) |
| POST | `/admin/reviewers/{id}/rotate-key` | ADMIN | `10/min` | Issue replacement key; previous key revoked immediately |
| POST | `/admin/reviewers/{id}/deactivate` | ADMIN | `10/min` | Deactivate reviewer (`409` for last remaining active ADMIN) |
| GET | `/policies` | any authenticated | `120/min` | Active policy profiles (key, version, bounds, required docs) |
| GET | `/policies/{profile_key}` | any authenticated | `120/min` | Full snapshot + content hash (`?version=`; unknown -> `404`) |
| POST | `/applications` | ADMIN, INTAKE | `30/min` | Create `DRAFT`; validates PAN/GSTIN, Decimal strings, active policy ticket/tenure; audits `APPLICATION_CREATED` |
| GET | `/applications` | any authenticated (`INTAKE`: own) | `120/min` | Filter `status`, `policy_profile_key`, `min_tier`; `IN_REVIEW` sorted tier desc, oldest first; keyset cursor |
| GET | `/applications/{id}` | any authenticated (`INTAKE`: own) | `120/min` | Read view with latest submission, current analysis run, decision |
| PATCH | `/applications/{id}` | ADMIN, INTAKE | `30/min` | `DRAFT` only; re-validates bounds & PAN/GSTIN; audits `APPLICATION_UPDATED` |
| POST | `/applications/{id}/retry` | ADMIN, INTAKE | `30/min` | `FAILED` only -> `PROCESSING`; resets `FAILED` submission or re-enqueues `PROCESSED` run |
| POST | `/applications/{id}/submissions` | ADMIN, INTAKE | `20/min` | Open version N+1 (`PENDING_UPLOAD`); optional `carry_forward_from_submission_id` |
| POST | `/applications/{id}/submissions/{sid}/files/presigned-url` | ADMIN, INTAKE | `20/min` | Register PDF, JPEG, or PNG (`declared_doc_type` optional); presigned S3 POST (`Content-Type` + size range) |
| POST | `/applications/{id}/submissions/{sid}/files/upload` | ADMIN, INTAKE | `20/min` | Dev only (`ENABLE_LOCAL_UPLOAD=true`, else `404`): direct multipart upload streamed to S3 |
| DELETE | `/applications/{id}/submissions/{sid}/files/{fid}` | ADMIN, INTAKE | `20/min` | Remove file row from open submission (storage object retained) |
| POST | `/applications/{id}/submissions/{sid}/complete` | ADMIN, INTAKE | `20/min` | `202`: S3 `head_object` checks -> `RECEIVED`, supersedes older submissions/active runs, enqueues `process_submission` |
| GET | `/applications/{id}/submissions` | any authenticated (`INTAKE`: own) | `120/min` | List submission versions newest first |
| GET | `/applications/{id}/submissions/{sid}` | any authenticated (`INTAKE`: own) | `120/min` | Single submission with file validation statuses, checksums, page ranges |
| GET | `/applications/{id}/review` | ADMIN, UNDERWRITER | `120/min` | Consolidated Review Package (`application`, `analysis_run`, `available_runs`, `manifest`, `key_metrics`, `findings`, `memo_draft_markdown`, `comments_required`) |
| GET | `/applications/{id}/manifest` | ADMIN, UNDERWRITER | `120/min` | Document manifest, label mismatches, duplicates, unknown/image-only pages, missing docs |
| GET | `/applications/{id}/metrics` | ADMIN, UNDERWRITER | `120/min` | Aggregate & monthly metrics (`?analysis_run_id=`) |
| GET | `/applications/{id}/findings` | ADMIN, UNDERWRITER | `120/min` | Ordered findings `CRITICAL -> LOW` (`?severity=&source=&analysis_run_id=`) |
| GET | `/applications/{id}/transactions` | ADMIN, UNDERWRITER | `120/min` | Keyset-paginated transactions with classification (`?category=&direction=&from=&to=&limit=&cursor=&analysis_run_id=`) |
| GET | `/applications/{id}/pages/{page_number}` | ADMIN, UNDERWRITER | `120/min` | Page text, `text_method`, `vision_confidence`, source file & page-in-file |
| GET | `/applications/{id}/memo` | ADMIN, UNDERWRITER | `120/min` | Latest Draft or Final deterministic Markdown memo + SHA-256 `content_hash` |
| POST | `/applications/{id}/decision` | UNDERWRITER (not creator, D-024) | `30/min` | `202`: validates `IN_REVIEW`, `AWAITING_DECISION` (`ERR_STALE_ANALYSIS`), tier comments (`ERR_COMMENTS_REQUIRED`); releases row lock before enqueuing `resume_analysis` |
| GET | `/audit/verify` | ADMIN, UNDERWRITER | `10/min` | Global SHA-256 hash-chain verification (`from_seq`, `to_seq`) |
| GET | `/applications/{id}/audit` | ADMIN, UNDERWRITER | `120/min` | Chronological `audit_events` timeline for an application |
| GET | `/applications/{id}/audit/verify` | ADMIN, UNDERWRITER | `10/min` | Verify hash chain up to an application's last event |

---

## 4. Current ingestion & document pipeline (M04–M06)
1. `app/tasks/ingestion.py` runs `ingest_submission` (`SplitterPipeline` default): downloads each `UPLOADED` file to `WORKER_TEMP_DIR` (`uploads/`), validates magic bytes (`%PDF-`, JPEG `FF D8 FF`, PNG `89 50 4E 47`), byte size (`<= MAX_FILE_BYTES`), encryption (`pdfplumber`), page count (`<= MAX_FILE_PAGES`), and image dimensions (`>= IMAGE_MIN_SIDE_PX` = `800` via Pillow). Always deletes temp files in `finally:`.
2. Computes SHA-256 checksums, global page numbers, and `set_checksum`; writes `SUBMISSION_RECEIVED`.
3. `app/splitter/page_text.py` extracts layout text (`PDF_TEXT`) or routes standalone images & image-only PDF pages through EXIF orientation normalization + 2,400 px max-side scaling to `app/splitter/vision.py` (`LLM_VISION`, cached per `(file_checksum, page_in_file, prompt_version)`).
4. `app/splitter/split.py` runs rule + batched LLM fallback splitting / declared-label verification and deduplication; `app/extractors/bank_statement.py` extracts transactions with running-balance checks and statement-overlap dedup. Persists `submission_pages`, `documents`, `bank_transactions`, writes `SUBMISSION_PROCESSED`, and enqueues `loanlens.workflow.run_analysis`.

---

## 5. Current workflow (M12–M13 LangGraph v2)
```
START -> load_context -> classify_transactions -> compute_metrics
      -> reconcile -> ai_review (stub -> AI_REVIEW_UNAVAILABLE hook if needed)
      -> evaluate_policy (+ Draft Memo) -> human_gate (interrupt) -> record_decision (+ Final Memo) -> END
```
- **Mandatory human gate (D-012/D-022):** Every run pauses at `human_gate` using `interrupt()`; only `POST /applications/{id}/decision` resumes via `loanlens.workflow.resume_analysis`.
- **Fail-to-human degradation (D-053..D-056, R-12):** Non-infrastructure analysis failures, unavailable classifier LLM (including `mock` mode), or inactive policy profiles record `SYSTEM` findings (`FND_SYS_*`), raise floor to Tier >= 3 (or Tier 4), and still reach `IN_REVIEW` + Draft Memo.
- **Checkpointer:** Persistent `AsyncPostgresSaver` shared pool per FastAPI / Celery process; `MemorySaver` allowed only when `APP_ENV in {"dev", "test"}`.
- **Webhooks:** Optional HMAC-SHA256 signed JSON notifications on `IN_REVIEW`, `FAILED`, and decision completion via `loanlens.webhooks.deliver`.

---

## 6. Current audit ledger (`audit_events` v2)
- **Authoritative:** Append-only `audit_events` table (`seq` bigserial under `pg_advisory_xact_lock`, canonical JSON `payload_hash`, `|`-delimited `prev_hash`/`self_hash`, triggers blocking `UPDATE`/`DELETE`).
- **Legacy (`strict_audit_ledger`):** Baseline table retained read-only per D-023 with no active runtime writers or endpoints.

---

## 7. Current configuration (env)
Canonical template in `.env.example`. Never log secrets (R-16).
- **Required:** `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB`, `POSTGRES_HOST`, `POSTGRES_PORT`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_REGION`, `S3_BUCKET_NAME`, plus the active provider's API key outside `dev`/`test`.
- **Application & Access:** `APP_ENV` (`dev`), `APP_VERSION` (`1.1.0`), `STARTUP_DB_TIMEOUT_SECONDS` (`15`), `BOOTSTRAP_ADMIN_API_KEY`, `ALLOWED_ORIGINS` (`""`). (`ADMIN_API_KEY` removed in `P1-14`.)
- **Submissions & Vision:** `MAX_FILE_BYTES`, `MAX_FILE_PAGES`, `MAX_FILES_PER_SUBMISSION`, `MAX_SUBMISSION_PAGES`, `IMAGE_MIN_SIDE_PX` (`800`), `PRESIGNED_URL_EXPIRY_SECONDS` (`3600`), `ENABLE_LOCAL_UPLOAD` (`false`), `WORKER_TEMP_DIR` (`uploads/`), `ENABLE_VISION` (`true`), `VISION_MODEL` (optional override), `VISION_RENDER_DPI` (`200`), `VISION_MIN_CONFIDENCE` (`0.70`).
- **LLM:** `LLM_PROVIDER` (`openai|anthropic|nvidia|mock`; `mock` only in `dev`/`test`), `OPENAI_MODEL` (`gpt-4o`), `ANTHROPIC_MODEL` (`claude-sonnet-5-5`), `NVIDIA_MODEL` (`nvidia/nemotron-3.5-super-vl-120b-a12b`), `LLM_TIMEOUT_SECONDS` (`120`), `LLM_MAX_RETRIES` (`3`).
- **Splitter / Classifier / Policy / Storage:** `SPLITTER_*`, `CLASSIFIER_*`, `POLICY_PROFILES_DIR` (`policies/profiles`), `POSTGRES_SSL`, `S3_ENDPOINT_URL`, `RATE_LIMIT_*`.
- **Celery / Webhooks / Observability / Testing:** `CELERY_BROKER_URL`, `CELERY_RESULT_BACKEND`, `WEBHOOK_URL`, `WEBHOOK_SECRET`, `LANGCHAIN_TRACING_V2` (`false`, D-026), `MLFLOW_TRACKING_URI`, `LOG_FORMAT`, `LOG_LEVEL`, `TEST_DATABASE_URL`, `EVAL_DATABASE_URL`.

---

## 8. Environment quirks (keep these)
- Python 3.13 on Windows can hang in `platform` WMI queries; keep the `platform.*` monkeypatches in `app/main.py` and `app/worker.py` (R-29).
- `asyncio.WindowsSelectorEventLoopPolicy()` is required for async `psycopg` on Windows (`app/main.py`, `app/worker.py`, tests). Note (`D-060`): `uvicorn 0.51.0` without `--reload` ignores `set_event_loop_policy` and uses `ProactorEventLoop` unless invoked with `--reload` (development) or explicit `loop_factory=asyncio.SelectorEventLoop`.
- Celery on Windows requires `--pool=solo`.
- Neon/managed Postgres: checkpointer pool uses short `max_idle`/`max_lifetime` and TCP keepalives.

---

## 9. Running today
```bash
uv sync --extra dev
uv run alembic upgrade head
uv run uvicorn app.main:app --reload
uv run celery -A app.worker.celery_app worker --loglevel=info --pool=solo
uv run pytest
uv run ruff check
uv run python -m eval.run --dataset synth/output/dev_v1 --llm stub
```

---

## 10. Known bugs and gaps
Status values: `OPEN`, `FIXED (task)`, `OBSOLETE (replaced by target design)`.

| ID | Area | Problem | Effect | Status |
|---|---|---|---|---|
| BUG-01..02 | Audit | Legacy ledger verifier bugs | Fixed via v2 `audit_events` ledger | FIXED (P0-02, retired P1-14) |
| BUG-03 | LLM | `LLM_PROVIDER=gemini` accepted as silent mock | Replaced by validated `openai\|anthropic\|nvidia\|mock` | FIXED (P0-04) |
| BUG-04 | Workflow | Legacy `execute` only logged | Legacy graph & routes deleted | OBSOLETE (P1-14) |
| BUG-05, BUG-07 | Workflow | Validation / LLM failure bypassed tier/route guards | Handled by graph v2 + `SYSTEM` floors | FIXED (P0-05 / P1-11) |
| BUG-06 | Workflow | Legacy large-doc `full_markdown` / regex extraction | Replaced by M05/M06; legacy deleted | OBSOLETE (P1-14) |
| BUG-08, BUG-09, BUG-14 | API / DB / Perf | Sync workflow HTTP call, stale evidence query, per-request checkpointer | Async Celery + shared pool + v2 pipeline | FIXED (P0-06 / P1-11) |
| BUG-10 | Auth | Shared API key | Per-reviewer `reviewers` table (`ADMIN_API_KEY` removed) | FIXED (P0-03 / P1-14) |
| BUG-11 | Storage | Legacy local `uploads/chunks/` storage | S3 presigned + worker temp cleanup; legacy deleted | OBSOLETE (P1-14) |
| BUG-12, BUG-15 | Deploy / Docs | Compose deps/mounts & missing `.env.example` | Fixed in compose + `.env.example` | FIXED (P0-09) |
| BUG-13 | Parsing | Legacy `parser.py` fragile regex heuristics | Replaced by `bank_statement.py`; `parser.py` deleted | OBSOLETE (P1-14) |
| BUG-16, BUG-18, BUG-21 | Deps / Config | Missing reportlab, stale Anthropic id, runtime pytest | Resolved in `pyproject.toml` / `config.py` | FIXED (P0-04/P0-08/P1-02) |
| BUG-17, BUG-19, BUG-20 | Audit / Workflow / Tests | Hash concat, `interrupt_before`, mock-only audit tests | Fixed in v2 trigger, `interrupt()` only, Postgres suite | FIXED (P0-02 / P0-05) |
| GAP-P4-SWEEPER | Workflow | Worker hard-crash mid-graph leaves run `RUNNING` until superseded | Deferred to Phase 4 recovery sweeper (`M12 §7a`) | OPEN (Phase 4) |
