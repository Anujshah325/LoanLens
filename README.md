# Governance-Aligned Financial AI Pipeline

A production-grade, enterprise-ready **Governance-Aligned Financial AI Pipeline** designed to maintain a strict boundary between probabilistic AI reasoning (LLMs) and deterministic system execution (Pydantic validation, financial calculations, and cryptographic audit ledgers).

---

## 🚀 Key Features & Architecture

### 1. **Decoupled Service Layer Architecture**
- **Thin HTTP Controllers (`app/api/routes.py`)**: Responsible strictly for HTTP routing, request parsing, authentication headers (`X-API-Key`), and response mapping.
- **Dedicated Service Layer**:
  - `DocumentIngestionService`: PDF upload validation (magic bytes, size caps), layout extraction, and financial evidence storage.
  - `WorkflowOrchestrationService`: LangGraph multi-agent orchestration, state persistence, risk-tiering evaluation, and human-in-the-loop gate handling.
  - `AuditService`: Retrieval and SHA-256 cryptographic chain verification for audit ledgers.

### 2. **Multi-Agent Governance Workflow (LangGraph)**
- **Agent 1 (Cross Examiner / Detective)**: Inspects financial evidence for numerical inconsistencies, revenue/expense anomalies, or tax discrepancies.
- **Agent 2 (Proposal Generator / Architect)**: Formulates structured, minimal JSON patches (diffs) to correct identified anomalies.
- **Deterministic Risk Tiering Engine**: Rules-based calculator assigning Risk Tiers (Tier 1–4). Tiers 3 & 4 (High/Critical) trigger a deterministic `human_gate` requiring human operator sign-off before state modification.
- **PostgreSQL Checkpointer**: Saves full execution graph state to Postgres (`AsyncPostgresSaver`) on `interrupt()`.

### 3. **Cryptographic Audit Ledger**
- Implements a tamper-evident audit trail where every node state transition is cryptographically chained using SHA-256 (`prev_hash` -> `self_hash`).
- Exposes verification logic to detect any unauthorized database modifications.

### 4. **Observability & Resilience**
- **LangSmith Tracing**: Full prompt tracing, token count tracking, and step latency monitoring.
- **MLflow Lineage**: Model tracking and pipeline execution logging.
- **Rate Limiting (`slowapi`)**: Prevents API abuse on workflow execution and upload endpoints.
- **Request Tracing (`X-Request-ID`)**: Middleware ensuring end-to-end request tracing across all logs and responses.
- **Automated Lifecycle Maintenance**: Lifespan cleanup hook deleting uploaded files older than configurable retention period (`UPLOAD_RETENTION_DAYS`).

---

## 🛠️ Tech Stack

- **Framework**: FastAPI (Async Python 3.13)
- **Agentic Workflow**: LangGraph, LangChain (`langchain-nvidia-ai-endpoints`, `langchain-openai`, `langchain-anthropic`)
- **Database & State**: PostgreSQL (Async SQLAlchemy 2.0 + asyncpg), `langgraph-checkpoint-postgres`
- **Data Validation & Parsing**: Pydantic v2 (Decimal fields for exact financial math), PyPDF
- **Security & Rate Limiting**: SlowAPI, Cryptographic Hash Chains (SHA-256)
- **Dependency Management**: `uv`

---

## 📋 Setup & Installation

### 1. **Prerequisites**
- Python `>= 3.13`
- `uv` installed (`pip install uv` or via standalone installer)
- PostgreSQL (Local Docker or cloud instance such as Neon.tech)

### 2. **Configure Environment**
Copy `.env.example` to `.env` and fill in required database credentials and provider API keys:
```bash
cp .env.example .env
```
Key configuration parameters in `.env`:
- `ADMIN_API_KEY`: API key for accessing protected endpoints (`X-API-Key` header).
- `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_HOST`, `POSTGRES_DB`, `POSTGRES_PORT`, `POSTGRES_SSL`
- `LLM_PROVIDER`: Choose from `nvidia`, `openai`, `anthropic`, or `gemini`.
- `NVIDIA_API_KEY` / `OPENAI_API_KEY` / `ANTHROPIC_API_KEY`

### 3. **Install Dependencies**
```bash
uv sync
```

### 4. **Run the Database (Local Docker)**
If running PostgreSQL locally via Docker Compose:
```bash
docker-compose up -d
```

### 5. **Run the Server**
```bash
uv run uvicorn app.main:app --reload
```
The server will start at `http://localhost:8000`. Interactive OpenAPI documentation will be available at `http://localhost:8000/docs`.

---

## 🧪 Testing

Run the full suite of unit and integration tests:
```bash
# Run unit tests (Schemas, Risk Tiering, Security)
uv run pytest tests/unit/ -v

# Run integration tests (API Routes)
uv run pytest tests/integration/ -v

# Run all tests
uv run pytest
```

---

## 📍 API Reference Overview

All protected routes require the header `X-API-Key: <ADMIN_API_KEY>`.

| Method | Endpoint | Description |
| :--- | :--- | :--- |
| `GET` | `/health` | Server & Database connectivity health check |
| `POST` | `/api/v1/documents/upload` | Upload PDF financial document for layout parsing & storage |
| `POST` | `/api/v1/workflows/start` | Trigger multi-agent governance pipeline for a borrower |
| `POST` | `/api/v1/workflows/{thread_id}/resume` | Resume human-gated workflow (decision: `APPROVED` / `REJECTED`) |
| `GET` | `/api/v1/audit/ledger/{borrower_id}` | Retrieve and verify cryptographic audit ledger |


