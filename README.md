# LoanLens

**LoanLens** is a backend underwriting copilot for lenders making small-business (MSME) loans in India. A borrower submits their financial documents (bank statements, GST returns, ITR, financial statements, credit bureau report, KYC, existing loan statements) either as one combined PDF or as labelled per-document files (PDF or image). LoanLens extracts and verifies the evidence, uses AI only to read and classify, computes every number deterministically in Python (`Decimal`), reconciles what was declared against what the documents prove, applies the lender's configurable policy profile to assign a risk tier, and hands the review package to a human underwriter for final approval or rejection — with every step recorded in a tamper-evident audit ledger.

> **Developers & AI Agents:** Read [docs/README.md](docs/README.md) first. The `docs/` directory is the single source of truth for LoanLens architecture, rules, roadmap, and module specifications.

---

## Documentation Index

- Start here: [docs/README.md](docs/README.md)
- Mandatory rules: [docs/RULES.md](docs/RULES.md)
- Current status & next task: [docs/PROGRESS.md](docs/PROGRESS.md)
- Target architecture & roadmap: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md), [docs/ROADMAP.md](docs/ROADMAP.md)
- Current legacy implementation details: [docs/CURRENT_STATE.md](docs/CURRENT_STATE.md)

---

## Prerequisites

- Python `>= 3.13` (see `.python-version`)
- [`uv`](https://docs.astral.sh/uv/) package manager
- PostgreSQL 15+ (local Docker Compose or external Postgres such as Neon)
- S3-compatible object storage (MinIO via Docker Compose or AWS S3)

---

## Setup & Running Locally

1. **Install dependencies:**
   ```bash
   uv sync
   ```

2. **Configure environment:**
   Ensure a `.env` file exists at the project root with your database, S3/MinIO, API key, and LLM provider settings (see [docs/CURRENT_STATE.md](docs/CURRENT_STATE.md#7-current-configuration-env) and [docs/modules/M01_platform_core.md](docs/modules/M01_platform_core.md#5-configuration-complete-target-list--keep-envexample-in-sync)).

3. **Start infrastructure (optional local Docker):**
   ```bash
   docker-compose up -d db redis minio
   ```

4. **Apply database migrations:**
   ```bash
   # Fresh database:
   uv run alembic upgrade head

   # Existing pre-Alembic database already carrying the legacy schema:
   uv run alembic stamp 20261201_1820
   ```

5. **Run the API server and Celery worker (two terminals):**
   ```bash
   # Terminal 1 — FastAPI server (http://localhost:8000, OpenAPI at /docs)
   uv run uvicorn app.main:app --reload

   # Terminal 2 — Celery worker (--pool=solo is required on Windows)
   uv run celery -A app.worker.celery_app worker --loglevel=info --pool=solo
   ```

---

## Testing

All tests run offline using mocks for DB, S3, and LLM providers:

```bash
# Run full suite
uv run pytest

# Run unit or integration suites separately
uv run pytest tests/unit/ -v
uv run pytest tests/integration/ -v
```

---

## Windows + Python 3.13 Note

On some Windows setups with Python 3.13, `platform.system()` / `platform.machine()` trigger a WMI query that can deadlock when SQLAlchemy or Boto3 loads. `app/main.py` and `app/worker.py` include `platform` monkeypatches and `WindowsSelectorEventLoopPolicy()` to avoid this; keep them intact when editing startup code (see [docs/RULES.md](docs/RULES.md) R-29).
