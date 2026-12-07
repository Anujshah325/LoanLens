# M12 — Workflow Orchestration

| Status | Phase | Code |
|---|---|---|
| DONE (Phase 1 graph v2 in `analysis_graph.py`; legacy `workflow.py`/`routes.py` retired in P1-14) | 0–1 (P1-11, P1-12, P1-14) | `app/services/analysis_graph.py`, `app/services/analysis_service.py`, `app/tasks/workflow.py`, `app/services/llm.py`, `app/services/decision_service.py`, `app/services/memo.py`, `app/services/webhooks.py` |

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

## 7a. Implementation notes (P1-11)
- **Verified:**
  - 6 real-Postgres tests (`tests/integration/test_workflow_postgres.py`):
    - an ingested synthetic application reaches `IN_REVIEW` with metrics, findings and a tier;
    - a failing node leads to `FND_SYS_*` (error class only, never the message), tier ≥ 3, still IN_REVIEW;
    - a superseded run stops at the next node;
    - an inactive profile forces tier 4;
    - an infrastructure failure → run and application FAILED;
    - approve/reject paths; resume twice → one decision.
  - 16 unit tests (`tests/unit/test_workflow_v2.py`), including the graph-structure test (record_decision only via human_gate; the gate has no exit to END) and task retry tests.
  - **Real Celery tasks** (`task.apply`) against Postgres with the **AsyncPostgresSaver** worker checkpointer (checkpoints confirmed in the `checkpoints` table), and **resume from a separate process**.
  - 4 deliberate code breaks, each caught.
- **Code layout:** graph v2 lives in `analysis_graph.py`, so the legacy graph keeps serving the legacy endpoints until P1-14 (removal needs approval). Nodes call `analysis_service` functions; each opens its own session and commits its step. State holds only ids and summaries.
- **Edges:** linear. After every node except the gate there is a conditional exit to END when the node reports `status = superseded`; the wrapper checks the run status (SUPERSEDED or FAILED) before each node. `human_gate → record_decision` is a plain edge.
- **Failures:**
  - `load_context`, `evaluate_policy` and `record_decision` are infrastructure: they raise, the task retries (30 s / 2 min / 5 min) and **continues the same run from its checkpoint** (`ainvoke(None)`), then `fail_run` (run and application FAILED, `ANALYSIS_FAILED`);
  - analysis nodes become SYSTEM findings (deterministic id per run + code, once);
  - **classifier batches failing (LLM unavailable, also mock mode) also raise `FND_SYS_CLASSIFIER_DEGRADED`** (D-054). In mock/dev every run is therefore tier ≥ 3;
  - a crash inside `evaluate_tier` → tier 4 with reason `TIERING_FAILED` (D-056).
- **Run creation** (`start_analysis_run`):
  - the submission must be PROCESSED and the application PROCESSING; any RUNNING/AWAITING_DECISION run → no-op (duplicate delivery);
  - the profile is pinned to the active version, else the **latest version of the key even if inactive**, which gives `FND_SYS_POLICY_UNAVAILABLE` and tier 4, still IN_REVIEW (D-053);
  - a key with no version at all → application FAILED + `ANALYSIS_FAILED` (no run);
  - `prompt_versions` and the LLM identity are stored on the run.
- **Tiering:** metrics are **recomputed unrounded** for reconcile and evaluate_policy (pure, deterministic), so findings and tier rules see the engine's exact values. The classification stats go into the `ANALYSIS_COMPLETED` payload (no column).
- **Resume:**
  - `resume_analysis` is a no-op unless the run is AWAITING_DECISION;
  - it validates the payload, then **checks the decider before resuming** (active UNDERWRITER, not the creator). A rejected decision would otherwise be consumed past the gate and replayed by every later resume (D-055);
  - validation/forbidden errors are not retried.
- **Follow-ups:**
  - Draft and Final credit memos (M13, completed in P1-12) and signed webhooks on `IN_REVIEW`, `FAILED`, and decision completion (P1-12);
  - Legacy workflow, lifespan `initialize_graph`, and `/workflows/*` routes retired in P1-14;
  - Recovery sweeper for an orphaned `RUNNING` run if a worker hard-crashes mid-graph remains open for Phase 4.

## 8. Dependencies
M03, M07–M11, M13, M14, M15.
