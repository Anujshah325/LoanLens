# M15 — Observability & Evaluation

| Status | Phase | Code |
|---|---|---|
| DONE for Phase-1 v1 (P1-13) + SC-11 vision eval (P1-15) + EV-01…EV-03 credibility (D-067…D-070) | 1 (P1-13, P1-15, EV-01…03), extended in 2–3 | `app/core/logging.py`, `app/core/middleware.py`, `app/services/llm.py`, `app/services/llm_usage.py`, `eval/{run.py, metrics.py, report.py, stats.py, cost.py, dataset_integrity.py, pricing.yaml}`, `eval/reports/`, `tests/unit/test_eval_harness.py`, `tests/unit/test_eval_credibility.py` |

## 1. Purpose
(a) Let developers and operators see what the system did (logs, traces, timings). (b) **Prove the AI works** by measuring accuracy against synthetic ground truth (M16) for every prompt/policy version — the evidence behind the success criteria SC-1…SC-10 in [VISION.md](../VISION.md).

## 2. Observability
### 2.1 Logs
- JSON logs (keep legacy formatter) with `request_id`, plus `application_id`, `submission_id`, `analysis_run_id` ContextVars set by API handlers and Celery tasks (propagate `request_id` in Celery headers).
- Levels: INFO for lifecycle events (submission received, node start/end with duration_ms), WARNING for degraded paths (LLM fallback, low confidence counts), ERROR for failures. Never log document text, narrations, identifiers or secrets (CODING_STANDARDS §6).

### 2.2 LLM tracing
- Every LLM call logs: purpose, provider, model, prompt_version, batch size, latency_ms, input/output token counts (when the provider returns them), success/failure.
- LangSmith: off by default (`LANGCHAIN_TRACING_V2=false`) because traces contain document text; enable only with synthetic data (R-17).
- MLflow: optional (`MLFLOW_TRACKING_URI`); used mainly for evaluation runs, not every production call. Keep the legacy 1-second reachability ping so startup never hangs.

### 2.3 Operational metrics (Phase 4 dashboards; collect from logs earlier)
Submissions/day, ingestion duration p50/p95, analysis duration, LLM error rate, % documents PARTIAL/FAILED, unknown-page rate, queue size by tier, time-to-decision.

## 3. Evaluation harness (`eval/`)
### 3.1 Command
```bash
uv run python -m eval.run --dataset synth/output/<dataset_name> [--llm real|stub] [--limit N] [--tag "<note>"]     [--pricing eval/pricing.yaml] [--allow-modified-dataset] [--eval-db-url ... --schema loanlens_eval]
```
- Before running, the dataset fingerprint in `dataset.json` is recomputed (EV-01, D-067); a mismatch
  stops the run, and a `test` split without checksums is refused.
- Each case runs inside `record_llm_usage()`; tokens, calls, LLM latency per purpose and ₹ (from
  `eval/pricing.yaml`) are reported (EV-02, D-068).
- A pack refused before analysis is scored, not fatal (D-070).
- For each case in the dataset: create an application with the persona's declared figures (via services, not HTTP), ingest the PDF, run the workflow to the human gate (Celery eager), then compare outputs with `ground_truth.json`.
- Uses a separate database/schema (`EVAL_DATABASE_URL`) — never the dev DB.

### 3.2 Measures (map to VISION SC ids)
| SC | Measure | Computation |
|---|---|---|
| SC-1 | Time to IN_REVIEW | wall-clock per case; p50/p95; target applies to ~60-page packs |
| SC-2 | Page classification accuracy | correct `detected_type` / total pages (with text) |
| SC-3 | Balance-validation pass rate on held-out layouts | rows balance-ok / rows, only documents whose layout is flagged `held_out` |
| SC-4 | Transaction classification accuracy | correct category / transactions; plus per-label precision/recall and confusion matrix; `UNCLASSIFIED` counts as wrong |
| SC-5 | Planted anomaly recall | planted anomalies detected (matching finding code, see §3.3) / planted |
| SC-6 | Finding precision | findings matching a planted anomaly or an "expected incidental" finding / total findings |
| SC-7 | Citation validity | findings whose citations resolve (page exists; transaction exists and is on that page) / findings |
| SC-8 | Code-computed numbers | static check: memo/finding numbers all present in metrics/values (memo checker from M13) |
| SC-9 | Human gate coverage | runs that reached `human_gate` / runs |
| SC-10 | Audit chain | `verify_chain` intact after the eval run; tamper test on a copy |
| SC-11 | Vision transcription quality | rows balance-ok / rows, only bank documents whose pages are `source: image` in ground truth; plus field-level exact-match rate of transcribed amounts vs ground truth |
| — | Label verification | detected `FND_DOC_TYPE_MISMATCH` on deliberately mislabelled files (recall) and none on correctly labelled ones (false-alarm rate) |
Also: extraction field accuracy for GST/ITR/financials (Phase 2–3), metric accuracy (verified revenue within ±0.5% of ground truth), EMI detection precision/recall.

### 3.3 Matching anomalies to findings
Ground truth lists planted anomalies with an expected finding code (e.g. `HIDDEN_EMI` → `FND_REC_UNDISCLOSED_EMI`). A planted anomaly counts as detected if a finding with that code exists. Ground truth may list `expected_incidental` codes (e.g. owner capital persona also triggers `FND_BANK_OWNER_CAPITAL_AS_INFLOW`), which count as correct for precision.

### 3.3a Intervals and breakdowns (EV-03, D-069)
Every ratio SC row carries a 95% interval (case-level bootstrap, Wilson fallback), the sample size
(units / cases), and an "At 95%" verdict against `>=` targets below 100%. Reports add per-source
(text PDF vs scanned), per-layout and per-finding-code (TP/FP/FN, precision, recall) tables.

### 3.4 Outputs
- Markdown report `eval/reports/<UTC timestamp>_<dataset>.md`: configuration (git commit if available, prompt versions, policy versions, provider/model), SC table with pass/fail vs targets, per-persona breakdown, confusion matrix, worst 20 errors with case ids.
- JSON report alongside for machines.
- MLflow run (if configured) with params (versions) and metrics (all measures).
- Record headline numbers in `docs/PROGRESS.md` → "Evaluation results" (R-26).

### 3.5 Rules
- Changing a prompt (version bump) requires an eval run with `--llm real` before the task is DONE, and the report path in PROGRESS.md.
- Tests (`pytest`) run the harness only in stub mode on a tiny dataset (3 cases) to keep it working.

## 4. Configuration
`EVAL_DATABASE_URL`, `MLFLOW_TRACKING_URI`, `LANGCHAIN_*`, `LOG_*`.

## 5. Tests and acceptance (P1-13)
Unit tests for each measure with small hand-made inputs; harness smoke test in stub mode; report generated on the synthetic set with numbers recorded in PROGRESS.md.

## 6. Dependencies
M16 (datasets), all pipeline modules.
