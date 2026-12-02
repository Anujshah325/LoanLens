# M12 — Workflow Orchestration

| Status | Phase | Code |
|---|---|---|
| PARTIAL (legacy graph in `app/services/workflow.py`) | 0 (P0-04/05/06), 1 (P1-11) | `app/services/workflow.py` (graph v2), `app/services/llm.py` (factory), `app/tasks/workflow.py` (Celery), `app/repositories/analysis_runs_repo.py` |

## 1. Purpose
Run the analysis for one submission as a durable, checkpointed **LangGraph** state machine that always ends at the **human gate**, then records the decision when the underwriter responds.

## 2. Responsibilities
- LLM factory (provider selection, lazy construction, retries).
- Analysis run lifecycle (`analysis_runs`).
- Graph definition, node error handling, human gate via `interrupt()`, resume.
- Celery tasks `run_analysis`, `resume_analysis`.
- Shared checkpointer pool per process.

## 3. Current implementation (legacy)
See CURRENT_STATE §5. Phase-0 tasks fix it in place (P0-04 provider config, P0-05 safety, P0-06 background execution) before graph v2 replaces it in P1-11.

## 4. Target design (graph v2)
### 4.1 State (JSON-native, small — IDs and summaries only)
```python
class AnalysisState(TypedDict):
    analysis_run_id: str
    application_id: str
    submission_id: str
    policy_profile_id: str
    classification_stats: dict | None
    metrics_computed: bool
    findings_count: int
    system_findings: list[str]        # FND_SYS_* codes raised by failed nodes
    risk_tier: int | None
    tier_reasons: list[dict]
    decision: dict | None             # {"decision": "APPROVED|REJECTED", "comments": str|None, "reviewer_id": str}
    status: str                       # last node status, informational
```
Full data (transactions, metrics, findings) is read from and written to tables by node code; the state never contains document text or transaction lists (keeps checkpoints small, avoids PII in checkpoints).

### 4.2 Nodes
| Node | Does | On failure |
|---|---|---|
| `load_context` | Loads application, submission, manifest, policy profile (pins version), sets run RUNNING, audit `ANALYSIS_STARTED` | Infrastructure failure → run FAILED (retry by task) |
| `classify_transactions` | M07 | Rule results kept; LLM failures → UNCLASSIFIED; stats recorded; if task-level exception → `FND_SYS_CLASSIFIER_DEGRADED` |
| `compute_metrics` | M08 → `analysis_metrics` | `FND_SYS_METRICS_FAILED` |
| `reconcile` | M09 → `findings` | `FND_SYS_RECONCILIATION_FAILED` |
| `ai_review` | M10 → AI findings (no-op until Phase 3) | `FND_SYS_AI_REVIEW_FAILED` |
| `evaluate_policy` | M11 tier + reasons → run.risk_tier; draft memo (M13); run AWAITING_DECISION; application → IN_REVIEW; audit `ANALYSIS_COMPLETED` | If policy unavailable → `FND_SYS_POLICY_UNAVAILABLE`, tier 4, still IN_REVIEW |
| `human_gate` | `decision = interrupt({"analysis_run_id": ..., "risk_tier": ..., "message": "Awaiting underwriter decision"})` | — |
| `record_decision` | M13 `record_decision(...)` → decision row, final memo, application terminal status, audit `DECISION_RECORDED`, run COMPLETED, webhook | Exception → task retries (idempotent on `analysis_run_id`) |

Edges are linear: `START → load_context → classify_transactions → compute_metrics → reconcile → ai_review → evaluate_policy → human_gate → record_decision → END`. There is **no** path that bypasses `human_gate` (D-012). Node wrappers catch exceptions, persist a SYSTEM finding with the error class name (not the message if it may contain document text), log with `logger.exception`, and continue (R-12).

Before every node, the wrapper checks the run is not `SUPERSEDED`; if it is, the node returns immediately and the graph ends (`Command(goto=END)`).

### 4.3 Celery tasks (`app/tasks/workflow.py`)
- `loanlens.workflow.run_analysis(submission_id)`: create `analysis_runs` row (`thread_id = str(analysis_run_id)`), call `graph.ainvoke(initial_state, config={"configurable": {"thread_id": ...}})` via `run_async`, which returns when the graph hits `interrupt()`.
- `loanlens.workflow.resume_analysis(analysis_run_id, decision_payload)`: `graph.ainvoke(Command(resume=decision_payload), config)`.
- Both idempotent: `run_analysis` refuses if an active run already exists for the submission; `resume_analysis` refuses if the run is not `AWAITING_DECISION` (returns current state).
- Retries: autoretry on infrastructure exceptions (DB/network), max 3, backoff.

### 4.4 Checkpointer
- One `AsyncConnectionPool` + `AsyncPostgresSaver` per process: created in the FastAPI lifespan for the API (used only for reads like `aget_state`), and lazily per Celery worker process (`worker_process_init` signal) for execution. Remove the per-request `get_checkpointer` dependency (BUG-14).
- `MemorySaver` only when `APP_ENV` ∈ {dev, test}.
- Keep Neon-friendly pool settings (`max_idle`, `max_lifetime`, keepalives) from legacy config.

### 4.5 LLM factory (`app/services/llm.py`)
```python
def get_llm(purpose: Literal["splitter","column_mapper","classifier","review","memo"]) -> BaseChatModel | None
```
- Provider from `LLM_PROVIDER` (openai | anthropic | nvidia | mock) — D-020. `mock` returns `None`; callers implement deterministic fallbacks (tests/dev only).
- Lazy, cached per (provider, model, purpose). `temperature=0`, timeout `LLM_TIMEOUT_SECONDS`.
- `llm_identity() -> (provider, model)` for audit.
- Shared `llm_retry` decorator (tenacity, `LLM_MAX_RETRIES`, exponential 2–8 s, reraise) — reuse legacy `_llm_retry` config.

### 4.6 Observability
Each node logs start/end with `analysis_run_id` and duration; LLM calls tagged with purpose and prompt version (M15). MLflow nested runs optional (only if `MLFLOW_TRACKING_URI` set).

## 5. Phase-0 changes to the legacy graph (before v2)
- P0-04: provider validation; `gemini` removed; updated model defaults.
- P0-05: remove `route_proposal` bypass → every run goes to `human_gate`; `validate`/LLM failures add a `SYSTEM` anomaly category and force tier ≥ 3; `route_document_size` returns only registered paths; compile without `interrupt_before` (only `interrupt()` in the node) and test resume with `MemorySaver`.
- P0-06: `/workflows/start` → Celery task + `202`; shared pool; COMPLETED-only evidence.

## 6. Configuration
`LLM_*`, `CLASSIFIER_*`, `REVIEW_*` (M01), `APP_ENV`.

## 7. Tests and acceptance (P1-11)
- Graph happy path with stub services → reaches interrupt; state snapshot `next == ("human_gate",)`.
- Each node failure → SYSTEM finding + continues to human gate with tier ≥ 3.
- Superseded run stops at next node.
- Resume with APPROVED/REJECTED → terminal status, decision row, audit event; resume twice → second is no-op.
- No code path reaches `record_decision` without passing `human_gate` (graph structure test).

## 8. Dependencies
M03, M07–M11, M13, M14, M15.
