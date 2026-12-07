# M01 — Platform Core

| Status | Phase | Code |
|---|---|---|
| DONE (Phase-0 core, P1-03 policy loading, P1-14 legacy removal, P1-15 Pillow/vision settings) | 0–1 | `app/main.py`, `app/core/{config,database,logging,middleware,rate_limit,errors,cleanup,storage,task_names}.py`, `migrations/`, `Dockerfile`, `docker-compose.yml`, `.env.example` |

## 1. Purpose
Everything every other module relies on: configuration, app startup/shutdown, database engine and sessions, migrations, logging with request ids, error types and HTTP error mapping, rate limiting, health/readiness, containers.

## 2. Responsibilities
- Load and validate settings from the environment (fail fast on invalid config).
- Create the FastAPI app, register routers, middleware, exception handlers.
- Lifespan: run safe startup checks, load policy profiles (M11), set up the LangGraph checkpointer pool (M12), bootstrap admin (M02).
- Provide `get_db()` session dependency and the async engine.
- Structured logging with `request_id`.
- Common error base class and envelope.
- Containers and local dev stack.

Out of scope: business logic, auth decisions (M02), workflow (M12).

## 3. Current implementation
See [CURRENT_STATE.md](../CURRENT_STATE.md) §2, §6, §7. Legacy runtime paths were retired in `P1-14`: lifespan runs stale-upload cleanup → S3 check → DB connectivity + Alembic check + policy profile sync (M11) → admin bootstrap (M02) → shared `AsyncPostgresSaver` checkpointer pool (`MemorySaver` fallback restricted to `dev`/`test`). Middleware order: `RequestIDMiddleware` → `SlowAPIMiddleware` → `CORSMiddleware`. Windows `platform` and `WindowsSelectorEventLoopPolicy()` guards remain in `app/main.py` and `app/worker.py`.

## 4. Target design
### 4.1 Startup sequence (lifespan)
1. `configure_logging()` (already at import).
2. Validate settings (pydantic raises on missing/invalid values). Validate `APP_ENV` and LLM provider rules (P0-04).
3. Check DB connectivity (timeout `STARTUP_DB_TIMEOUT_SECONDS`, default 15). **Do not run migrations automatically**; if `alembic` head ≠ DB revision, log ERROR and (outside dev) refuse to start.
4. Load policy profiles from `POLICY_PROFILES_DIR` (M11) → snapshot to DB; invalid profile = startup failure.
5. Bootstrap admin if needed (M02).
6. Storage check (non-fatal warning, timeout 10 s).
7. Create the shared `AsyncConnectionPool` + `AsyncPostgresSaver`, `setup()`, compile graph (M12). `MemorySaver` fallback **only** when `APP_ENV` ∈ {dev, test}; otherwise startup fails (pausing for days requires durable state).
8. Remove the `run_cleanup()` call once legacy upload flow is retired (P1-14); worker deletes its temp files itself.

### 4.2 Error handling
- `app/core/errors.py`:
```python
class LoanLensError(Exception):
    code: str = "ERR_INTERNAL"; http_status: int = 500
    def __init__(self, message: str, *, details: dict | None = None): ...
class NotFoundError(LoanLensError): code="ERR_NOT_FOUND"; http_status=404
class InvalidStateError(LoanLensError): code="ERR_INVALID_STATE"; http_status=409
class ValidationFailedError(LoanLensError): code="ERR_VALIDATION"; http_status=422
class ForbiddenError(LoanLensError): code="ERR_FORBIDDEN"; http_status=403
# … one subclass per code in API_SPEC §3
```
- `app/api/errors.py` registers handlers for `LoanLensError`, `RequestValidationError` (→ `ERR_VALIDATION` with field list), `RateLimitExceeded` (→ `ERR_RATE_LIMITED`), and a catch-all (→ `ERR_INTERNAL`, logs exception, hides details). All include `request_id`.

### 4.3 Health and readiness
- `GET /health`: returns 200 if the process is up. No dependency checks (used by container liveness).
- `GET /ready`: DB `SELECT 1`, storage `head_bucket` (403 counts as ok, matching legacy behaviour), checkpointer type. 503 if DB or storage fails.

### 4.4 Database
- Async engine `postgresql+psycopg://` with `pool_pre_ping=True`, `pool_recycle=300` (keep: Neon drops idle connections).
- Sessions: `async_sessionmaker(expire_on_commit=False)`; `get_db()` dependency; Celery tasks open their own sessions.
- Alembic: `migrations/env.py` uses the sync URL (`postgresql://`, psycopg) for simplicity; revisions named `YYYYMMDD_HHMM_<slug>.py`.

### 4.5 Logging
Keep `app/core/logging.py`. Add `application_id`/`analysis_run_id` ContextVars set by tasks and request handlers so logs correlate across API and worker. Celery tasks propagate `request_id` via task headers.

### 4.6 Containers
- Dockerfile: keep multi-stage; install only non-dev deps (`uv sync --frozen --no-dev`) after P0-08.
- Compose services: `api`, `worker` (same image, celery command), `db`, `redis`, `minio`, optional `mlflow`. `api`/`worker` depend on healthy `db`, `redis`, `minio`. Bind-mount `uploads/` only for local upload mode.

## 5. Configuration (complete target list — keep `.env.example` in sync)
| Variable | Type | Default | Notes |
|---|---|---|---|
| `APP_ENV` | `dev\|test\|staging\|prod` | `dev` | Gates mock LLM, MemorySaver, local upload |
| `APP_VERSION` | str | from package | Reported by `/health` |
| `BOOTSTRAP_ADMIN_API_KEY` | str | none | Used once if no admin exists (M02) |
| `ALLOWED_ORIGINS` | csv | `""` | CORS |
| `POSTGRES_USER/PASSWORD/DB/HOST/PORT` | str | required | |
| `POSTGRES_SSL` | str | none | e.g. `require` |
| `STARTUP_DB_TIMEOUT_SECONDS` | int | 15 | |
| `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_REGION`, `S3_BUCKET_NAME` | str | required | |
| `S3_ENDPOINT_URL` | str | none | MinIO URL |
| `PRESIGNED_URL_EXPIRY_SECONDS` | int | 3600 | |
| `MAX_FILE_BYTES` | int | 26214400 (25 MB) | Per uploaded file (M04) |
| `MAX_FILE_PAGES` | int | 300 | Per PDF file |
| `MAX_FILES_PER_SUBMISSION` | int | 50 | D-031 |
| `MAX_SUBMISSION_PAGES` | int | 400 | Total across files |
| `IMAGE_MIN_SIDE_PX` | int | 800 | Images smaller than this are rejected |
| `ENABLE_VISION` | bool | true | Read images/scanned pages with LLM vision (D-032); false → such pages are `NONE` + finding |
| `VISION_MODEL` | str | provider's vision-capable model (set per provider docs, R-04) | M05 |
| `VISION_RENDER_DPI` | int | 200 | Rendering scanned PDF pages to images |
| `VISION_MIN_CONFIDENCE` | decimal | 0.70 | Below → page marked low legibility (finding) |
| `ENABLE_LOCAL_UPLOAD` | bool | false (true allowed only in dev/test) | |
| `WORKER_TEMP_DIR` | path | `uploads/` | Temp files deleted after processing |
| `CELERY_BROKER_URL` | str | `sqla+sqlite:///celery_broker.sqlite` | Redis in compose |
| `CELERY_RESULT_BACKEND` | str | `db+sqlite:///celery_backend.sqlite` | |
| `LLM_PROVIDER` | `openai\|anthropic\|nvidia\|mock` | `mock` in dev/test, required otherwise | D-020 |
| `OPENAI_API_KEY`, `OPENAI_MODEL` | str | —, set per provider docs | |
| `ANTHROPIC_API_KEY`, `ANTHROPIC_MODEL` | str | —, set per provider docs | Update stale default (BUG-18) |
| `NVIDIA_API_KEY`, `NVIDIA_MODEL` | str | — | |
| `LLM_TIMEOUT_SECONDS` | int | 120 | |
| `LLM_MAX_RETRIES` | int | 3 | |
| `CLASSIFIER_BATCH_SIZE` | int | 50 | M07 |
| `CLASSIFIER_MIN_CONFIDENCE` | decimal | 0.70 | M07 |
| `SPLITTER_MIN_CONFIDENCE` | decimal | 0.60 | M05 |
| `SPLITTER_LLM_BATCH_PAGES` | int | 10 | M05 |
| `SPLITTER_LLM_MAX_CHARS_PER_PAGE` | int | 2000 | M05 |
| `BANK_BALANCE_TOLERANCE` | decimal | 0.01 | M06 |
| `COLUMN_MAPPER_SAMPLE_ROWS` | int | 3 | M06 |
| `REVIEW_MAX_CHARS` / `REVIEW_CHUNK_CHARS` | int | 120000 / 8000 | M10 |
| `REVIEW_MAX_FINDINGS` / `REVIEW_MIN_CONFIDENCE` | int / decimal | 20 / 0.6 | M10 |
| `TEST_DATABASE_URL` | str | none | Enables `@pytest.mark.postgres` tests (M14) |
| `EVAL_DATABASE_URL` | str | none | Separate DB for evaluation runs (M15) |
| `POLICY_PROFILES_DIR` | path | `policies/profiles` | M11 |
| `LANGCHAIN_TRACING_V2` | bool | **false** (changed from legacy `true`) | Avoid sending document content to LangSmith by default |
| `LANGCHAIN_API_KEY`, `LANGCHAIN_PROJECT` | str | —, `loanlens` | |
| `MLFLOW_TRACKING_URI` | str | none (disabled) | |
| `LOG_FORMAT` | `json\|text` | `json` | |
| `LOG_LEVEL` | str | `INFO` | |
| `WEBHOOK_URL`, `WEBHOOK_SECRET` | str | none | M13 |
| `UPLOAD_RETENTION_DAYS` | int | 90 | Legacy cleanup; removed with P1-14 |
| `RATE_LIMIT_*` | str | see API_SPEC §4 | e.g. `RATE_LIMIT_DECISION=30/minute` |

## 6. Edge cases
- Missing required env → process exits with a clear message listing missing keys (never prints values).
- DB reachable but migrations behind → refuse start outside dev.
- Windows: keep monkeypatches (R-29).

## 7. Tests and acceptance
- Settings validation tests (provider/env combinations, local-upload gating).
- Error handler tests: each `LoanLensError` subclass → right status + envelope + request id.
- `/health`, `/ready` tests with mocked DB/storage.
- AC for Phase 0 tasks P0-01, P0-07, P0-08, P0-09 in ROADMAP.

## 8. Dependencies
None (foundation). Used by all modules.
