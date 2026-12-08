# PROGRESS.md — Live Project Status and Handoff Log

> **Update this file at the end of every session (R-26).** Write for a stranger (R-27). Newest entries at the top of each section.

---

## Snapshot
| Item | Value |
|---|---|
| Current phase | **Phase 1 — Core Value (COMPLETE)** (`P0-01`…`P0-09`, `P1-01`…`P1-15`, `FQ-1`) |
| **NEXT task** | **EV-05 error analysis** ([EVALUATION_PLAN.md](EVALUATION_PLAN.md) §11): the remaining finding-precision gap is `FND_DOC_MISSING_REQUIRED` (108 of 114 false positives; GST/ITR not in Phase-1 packs). EV-04 (rules-only vs Bedrock) DONE 2026-12-08 (D-075). Phase 2 (`P2-01`+) follows. |
| Then | Phase 2 (GST/ITR) → Phase 3 (Financials/Bureau/KYC/Loans & AI review) → Phase 4 |
| Verified baseline | `uv run pytest -q` → **633 passed, 33 skipped** (2026-12-08, after EV-07 + edge-case pass D-072); `tests/integration` on local Postgres 15 (`TEST_DATABASE_URL`): **60 passed / 60**; `eval.run --schema loanlens_eval` Postgres-mode smoke on `ci` data: OK; `ruff check app eval synth migrations tests` clean; ci_v1 eval gate passes. |
| Last updated | 2026-12-07 — Evaluation credibility EV-01…EV-03 (splits + checksums, cost telemetry, confidence intervals) |

## In progress / handoff notes

**Evaluation credibility EV-01…EV-03 (2026-12-07, D-067…D-070, [EVALUATION_PLAN.md](EVALUATION_PLAN.md)):**
- EV-01: `synth/splits.py`, `python -m synth.generate --split {dev,test,stress,ci} [--overwrite]`; `dataset.json` has per-file SHA-256 + `dataset_sha256`; `eval/dataset_integrity.py` verifies before every run. Generated `dev_v2`, `test_v1`, `stress_v1`, `ci_v1` (fingerprints in EVALUATION_PLAN §9; `synth/output/` is git-ignored, regenerate with the listed commands).
- EV-02: `app/services/llm_usage.py` (callback + `llm_call_config` at the four LLM call sites), `eval/cost.py`, `eval/pricing.yaml` (**verify prices before publishing**; Nemotron is unpriced until a price is entered).
- EV-03: `eval/stats.py`; reports now show 95% CI, sample size, per-source / per-layout / per-finding-code tables and a cost section.
- Harness fixes found while verifying: refused packs are scored instead of aborting; `--schema` mode escaped `%` for Alembic and now pins the version table to the eval schema (previously wrote into `public`).
- Test fakes for LLMs now accept `invoke(messages, config=None)` like real Runnables.
- **First held-out baseline** (rules only, no LLM) on `test_v1`: see Evaluation results. Do not tune on `test_v1`; use `dev_v2`.

**Review fixes (2026-12-07, D-062, D-063):**
- Vision cache no longer re-uses classification signals (`vision_only_signals` in `app/splitter/vision.py`; signal order in `app/splitter/split.py`); test `test_cached_page_signals_never_override_the_fresh_classification`.
- Dev quick-login now needs `ENABLE_DEV_LOGIN=true` **and** `APP_ENV=dev` (`settings.dev_login_enabled`), own rate limit `RATE_LIMIT_DEV_LOGIN`, race-safe first login. **Local `.env` must add `ENABLE_DEV_LOGIN=true`** for the frontend role launcher.
- `ruff format` applied to the files touched in P1-13…P1-15/D-061.
- Dev quick-login re-uses a role's still-valid key, so tabs no longer log each other out (D-064).
- Vision calls run concurrently (`VISION_MAX_CONCURRENCY`, default 4; D-065).
- `app/core/bootstrap.py` holds the start-up fixes; `app/main.py`, `app/worker.py` and `app/core/database.py` are now lint- and format-clean (D-066).

**UX Improvement — Landing Portal & Dev Role Launcher (2026-12-06, D-061):**
- Built backend `get_reviewer_by_email` (`app/repositories/reviewers_repo.py`), `issue_dev_operator_session` (`app/services/reviewer_service.py`), and `GET /api/v1/auth/dev-mode` + `POST /api/v1/auth/dev-login` (`app/api/routers/auth.py`, returning `404` outside `APP_ENV == "dev"`).
- Updated frontend `D:\financial ai frontend`: added BFF `/api/auth/dev-mode` and `/api/auth/dev-login` routes sealing ephemeral keys inside `HttpOnly` cookies, replaced `/` auto-redirect (`src/app/page.tsx`) with LoanLens Landing Portal + One-Click Dev Role Cards (`INTAKE`, `UNDERWRITER`, `ADMIN`), and added `Back to LoanLens Home` link on `/login`.
- Added backend tests (`tests/unit/test_identity_access.py`, `tests/integration/test_reviews_and_auth_api.py`) and frontend tests (`src/app/api/__tests__/bff-routes.test.ts`, `src/app/__tests__/landing-page.test.tsx`).

**Phase 1 Completion (`P1-13` + `P1-15` + `P1-14`) handoff notes (2026-12-05):**
- **P1-13 (M15 Evaluation Harness):** Built `eval/{run,metrics,report}.py` (`--llm stub|real`, `--limit`, `--tag`, `--dataset`), Markdown/JSON reports in `eval/reports/`, SC-1..SC-11 scoring (incl. SC-10 audit chain + tamper test in DB mode), deterministic memo number guard (`SC-8`), and unit tests (`tests/unit/test_eval_harness.py`).
- **P1-15 (Images + LLM Vision):** Added `pillow` runtime dependency, EXIF/resolution normalization and `IMAGE_MIN_SIDE_PX` (`800`) validation, `app/prompts/vision.py`, `app/splitter/vision.py` (multimodal `ChatOpenAI` + `enable_thinking=False` for NIM `nvidia/nemotron-3.5-super-vl-120b-a12b`, checksum+page+prompt cache), wired `vision_llm` across ingestion + `eval/run.py` (fixing synthetic checksum collision bug), added `--images-ratio` in `synth/generate.py` & `synth/docs/image_render.py`, and tested with `tests/unit/test_vision.py`, `tests/unit/test_submissions.py`, and `vision_v1` live eval (`SC-11=1.0000`, `SC-4=1.0000`).
- **P1-14 (Legacy Retirement + E2E):** Retired legacy `/documents/*`, `/workflows/*`, legacy `/audit/*` routes, legacy graph/parser/service modules (`app/api/routes.py`, `app/services/{workflow,workflow_service,document_service,parser,prompts}.py`, `app/models/schemas.py`), legacy Celery tasks, legacy `AuditService`, `ADMIN_API_KEY`, and 11 legacy unit test files (retaining `DocumentEvidence` & `StrictAuditLedger` ORM definitions read-only per D-023). Fixed `migrations/env.py` `sqlalchemy.url` override and released the `SELECT ... FOR UPDATE` row lock before `enqueue_decision_resume` in `app/services/decision_service.py`. Added `tests/integration/test_phase1_e2e.py`.
- **Full-Stack Verification:** Offline pytest (`558 passed, 33 skipped`), real-Postgres integration on isolated Neon `loanlens_test` (`33/33` `@pytest.mark.postgres` + `2` offline tests in `test_phase1_e2e.py`), DB-backed M15 eval on `loanlens_eval` (`SC-10=1.0000`), and live Chrome E2E against `D:\financial ai frontend` (`22` Vitest files / `96` tests + `typecheck` + `lint` + production `next build`, plus `14` Playwright screenshots in `eval/screenshots/`). Note: Docker Desktop was stopped in this environment, so live E2E used an isolated local HTTP S3 emulator (`:9000`) and SQLite Celery broker alongside real Neon Postgres and real NVIDIA NIM.
- **Open items for Phase 2+:** Phase-2/3 document extractors (`GST_RETURN`, `ITR`, `FINANCIAL_STATEMENT`, `BUREAU_REPORT`, `KYC`, `LOAN_STATEMENT`), LLM `ai_review` node implementation (`M10`), and a Phase-4 recovery sweeper for `RUNNING` runs interrupted by a hard worker crash.

**FQ-1 + P1-12 handoff notes (2026-12-04):**
- Built:
  - `GET /api/v1/auth/me` (`app/api/routers/auth.py`) reusing shared `serialize_reviewer()` in `app/services/reviewer_service.py` (also shared by `app/api/routers/admin.py`).
  - `app/repositories/analysis_repo.py` (`list_runs_for_application`) and `app/repositories/transactions_repo.py` (`list_classified_transactions_page` with left join + keyset cursor pagination).
  - `app/services/memo.py` (deterministic Credit Memo v1 Markdown renderer with Indian `Decimal` currency formatting, `CRITICAL -> LOW` findings + citations, `hash_memo_markdown`, `persist_credit_memo`).
  - `app/services/review_package.py` (`build_manifest_view`, `get_review_package_payload`, `get_manifest_payload`, `get_metrics_payload`, `get_findings_payload`, `get_transactions_payload`, `get_page_evidence_payload`, `get_memo_payload`, `generate_and_save_run_memo`; all read endpoints support `?analysis_run_id=`).
  - `app/services/webhooks.py` + `app/tasks/webhooks.py` (`loanlens.webhooks.deliver` Celery task with `X-LoanLens-Signature: sha256=<hmac>`, 10 s timeout, retries `(30, 120, 600)`s; registered in `app/worker.py`).
  - `app/services/decision_service.py` (`submit_decision` validating `IN_REVIEW`, D-024 creator SoD, `ERR_STALE_ANALYSIS` 409, `ERR_COMMENTS_REQUIRED` 422, enqueuing `RESUME_ANALYSIS_TASK` -> `202 Accepted`; Final memo persisted inside `db.begin_nested()` on `record_decision` with `memo_hash` recorded in `DECISION_RECORDED`).
  - `app/api/routers/reviews.py` mounted in `app/main.py` (`RATE_LIMIT_DECISION = "30/minute"` in `app/core/config.py`).
  - Wired Draft memo savepoint + post-commit `IN_REVIEW` webhook in `app/services/analysis_service.py`, plus post-commit `FAILED` webhooks in `analysis_service.fail_run` and `ingestion_service._fail`. Removed unused `_emit_status_webhook` from `app/services/application_service.py` and added `comments` to `DecisionSummary`.
- Verified:
  - `tests/unit/test_memo.py` (4), `tests/unit/test_webhooks.py` (4), `tests/unit/test_review_package.py` (5), `tests/integration/test_reviews_and_auth_api.py` (15), plus full suite `uv run pytest -q` (`678 passed, 32 skipped, 1 warning`) and `uv run ruff check` on all new/modified modules.
- **Not verified in this environment:** 32 `@pytest.mark.postgres` integration tests (skipped because `TEST_DATABASE_URL` is not set).
- **For P1-13 (M15):** synthetic ground truth + M06/M07/M08/M09/M11 pipeline metrics are ready to score; remember to ask user approval before spending paid LLM tokens on SC-4 if enabled.
_Nothing half-done._

**P1-11 handoff notes (2026-12-03, Claude):**
- Built: `app/services/analysis_graph.py` (graph v2), `app/services/analysis_service.py` (run lifecycle + node work), `app/tasks/workflow.py` (`run_analysis`, `resume_analysis`), `app/services/decision_service.py` (decision core). Details in M12 §7a.
- Verified:
  - 6 Postgres tests and 16 unit tests;
  - real Celery tasks with the AsyncPostgresSaver checkpointer, plus resume from a second process;
  - 4 deliberate code breaks, each caught;
  - no schema change.
- **Problems found and fixed:**
  1. **A rejected decider could permanently block a case** (the bad payload was consumed past the gate and replayed on every resume). The decider is now checked before resuming (D-055).
  2. **M03 vs M12 conflict on an unavailable policy:** the latest version is pinned and the case goes to tier 4 in review (D-053).
  3. A missing classifier LLM now counts as degraded (D-054).
  4. A tiering crash no longer blocks review (D-056).
- **For P1-12 (M13):**
  - `POST /applications/{id}/decision` validates (UNDERWRITER, not creator, IN_REVIEW, current run AWAITING_DECISION → else `ERR_STALE_ANALYSIS`, comments rule) and enqueues `RESUME_ANALYSIS_TASK` with `{"decision","comments","reviewer_id"}`;
  - `record_decision` already writes the decision, terminal status, run COMPLETED and `DECISION_RECORDED` (`memo_hash: None` for now). Add the memo (draft at `evaluate_policy`, final at decision) and the webhook.
- **Known gap:** a run left RUNNING by a hard-crashed worker is never retried (no sweeper). Note it for P4.
_Nothing half-done._

**P1-10 handoff notes (2026-12-02, Claude):**
- Built: `app/engine/reconciliation.py` (pure), `app/engine/finding_templates.py`, `app/services/reconciliation_service.py`. Details in M09 §7a.
- Verified:
  - **100/100 synthetic cases** produce exactly the generator's planted + incidental findings;
  - 49 unit tests and 2 Postgres tests (citations resolve to real pages/transactions);
  - 5 deliberate code breaks, each caught;
  - no schema change.
- **Issues found and fixed:**
  1. Two hard-coded credit thresholds in the M09 text (owner capital ₹1,00,000; understated 50%) are now profile fields with those defaults (D-050).
  2. PAN harvesting from any page would have raised CRITICAL mismatches from counterparties' PANs on statements; it is now limited to identity documents (D-051).
  3. Missing-document and skipped-file findings had no possible page citation under the Citation model; they now cite a `field` (D-052).
- **For P1-11 (M12):**
  - the node order is `classify_transactions` → `compute_and_store_metrics` → `reconcile_and_store` (pass the metrics returned by the previous step) → AI review → `evaluate_tier(findings, metrics, spec)`;
  - findings carry post-override severity;
  - raise `FND_SYS_*` findings yourself when a node fails, with source SYSTEM; reconciliation keeps them on re-run;
  - `FND_SYS_CLASSIFIER_DEGRADED` should use the classifier stats (e.g. `batches_failed > 0`).
_Nothing half-done._

**P1-09 handoff notes (2026-12-02, Claude):**
- Built: the pure engine `app/engine/{inputs,metrics,emi,patterns}.py` and `app/services/metrics_service.py`. Details in M08 §6a.
- Verified:
  - **690/690 values agree** with the synthetic generator's independent metric code (69 cases);
  - 24 hand-computed unit tests and 1 Postgres test;
  - 7 deliberate code breaks, each caught;
  - `alembic check` shows no drift.
- **Errors found and fixed:**
  1. **P1-07 tag bug:** "RETURN CHARGES" lacked `BOUNCE_CHARGE`, so bounce charges would have counted as bounces (D-049).
  2. **Spec gap:** NACH return charges could form a fake EMI series; bounce rows are now excluded from EMI detection (D-048).
  3. Metrics no longer use FAILED or duplicate statements (D-048).
- **For P1-10 (M09):**
  - metrics come back from `compute_and_store_metrics` (unrounded) and from `analysis_metrics` (rounded);
  - None values carry `details.reason`;
  - EMI series, bounce ids and round-trip id pairs are in details for citations;
  - `window_months.details` has `months`, `window_start/end`, `full_months_available`, `min_months_required` and `excluded_statements`.
- **For P1-11:** call `compute_and_store_metrics` after `classify_transactions`, inside the same run.
_Nothing half-done._

**P1-08 handoff notes (2026-12-02, Claude):**
- Built: `app/services/classifier.py` (rules, amount bands, masked LLM batches, validation, consistency count, `build_classifier_inputs`, `classify_transactions`) and `app/prompts/classifier.py` (label table, 10 synthetic few-shot examples). Details in M07 §7a.
- Verified:
  - 38 unit tests and 1 Postgres test;
  - 6 deliberate code breaks, each caught;
  - rule precision 140/140 on 40 synthetic cases;
  - `alembic check` shows no drift.
- **Not verified:** accuracy with a real LLM (SC-4 ≥ 95%). It needs a paid provider key — run it in P1-13 (M15) and ask the user before spending.
- **Spec errors found and fixed (D-047):**
  1. The tax rule would have turned GST-on-bank-charge lines into tax payments.
  2. Self cheques would have become self transfers instead of cash withdrawals.
- Privacy: account numbers inside narrations are now masked before reaching the LLM.
- **For P1-09 (M08):** read categories from `transaction_classifications` for the run, joined to `bank_transactions`. `UNCLASSIFIED` is never revenue (D-030).
- **For P1-11:**
  - call `build_classifier_inputs` then `classify_transactions(db, run_id, submission_id, llm=get_llm("classifier"), ...)`;
  - persist the returned stats;
  - M09 needs `unclassified/total` for `FND_SYS_CLASSIFIER_DEGRADED`.
_Nothing half-done._

**P1-07 handoff notes (2026-12-02, Claude):**
- Built: the bank statement extractor (`app/extractors/`), the column-mapper prompt, and extraction + transaction persistence in `document_pipeline.py`. Details in M06 §11a.
- Verified:
  - 8,427/8,427 rows exact on 60 combined-PDF cases across all 6 layouts and personas, with 100% passing the balance check;
  - 87 unit and 5 Postgres tests;
  - 6 deliberate code breaks, each caught;
  - the 21-check API run passes; `alembic check` shows no drift.
- **Errors found and fixed during P1-07:**
  1. **Wrong column for right-aligned amounts** under left-aligned headers (layout L2: every deposit landed in the balance cell, 146 rows lost). The column-assignment rule was rewritten.
  2. **The LLM column mapper could never run** for fully unknown headers, because header detection needed known names. Added a structural header fallback (D-046).
  3. **Extraction ~8× slower than necessary:** `extract_tables()` ran first on every page and pages were parsed twice. Now the word reader goes first and words are shared from M05: 9.3 s → 1.1 s per case (D-043).
  4. **A statement duplicated in two files was stored as "EXTRACTED, 0 rows, ratio 1.0"**, and the pipeline also kept the status from before de-duplication. Both are fixed; the duplicate is now SKIPPED (D-044).
  5. **Per-row issues could balloon** `extraction_summary`; they are now capped (D-045).
- **For P1-08:** classify `bank_transactions` per analysis run. `rule_tags` and `counterparty_key` are already on every row (M07 rule pass). Rows are in chronological `row_index` order per document.
- **For P1-10:** extraction issues are in `documents.extraction_summary.issues`; status PARTIAL/FAILED/SKIPPED (`reason`) are in `documents.extraction_status`.
_Nothing half-done._

**P1-06 handoff notes (2026-12-02, Claude):**
- Built:
  - `app/splitter/` (page text, rules, LLM fallback, smoothing, grouping, verification, duplicates, manifest);
  - `app/prompts/splitter.py`;
  - `app/services/document_pipeline.py` (now the default ingestion pipeline);
  - the empty extractor registry `app/extractors`.
  Details in M05 §7a.
- Verified:
  - 35 unit tests and 4 real-Postgres tests;
  - 4 deliberate code breaks, each caught;
  - the P1-05 tests still pass with the real pipeline;
  - the 21-check API run passes; `alembic check` shows no drift (no schema change).
- Accuracy on 50 synthetic cases: rules only 95.5% (the only misses are cover letters → UNKNOWN instead of OTHER); with an LLM stub 100%, exact document split 50/50. **A real-LLM measurement is still open** (P1-13).
- **For P1-07:**
  - register the bank extractor in `app/extractors.EXTRACTORS[BANK_STATEMENT]`;
  - run it in `document_pipeline._extraction_status`/`persist_split`, i.e. replace the PENDING branch. Extractors get each document's pages (`submission_pages.page_text`, layout text) and the local PDF path, which is valid only during the pipeline call;
  - write rows in the same session (not committed) with upserts.
- **For P1-10 (M09):**
  - mismatch kind is in `documents.extraction_summary.mismatch` (`WHOLE_FILE` → HIGH, `EXTRA_DOCUMENT` → MEDIUM);
  - duplicates are in `manifest.duplicate_files`; image-only pages in `manifest.image_only_page_numbers`; missing documents in `manifest.missing_required_documents`.
- D-041 (DECLARED page confidence 0.800) is a default — confirm with the user.
_Nothing half-done._

**P1-05 handoff notes (2026-12-02, Claude):**
- Built: submission intake API (6 endpoints), `submission_service`, `ingestion_service`, and the Celery task `loanlens.ingestion.process_submission` (`app/tasks/ingestion.py`). Details in M04 §7a.
- Verified:
  - real Postgres: 10 integration tests (combined / one-by-one / mixed, carry-forward, supersede incl. active run, idempotent re-run, every failure path, retry, local upload, concurrent opens) and 21/21 HTTP checks;
  - the task wrapper runs in-process;
  - `alembic check` shows no drift (no schema change in P1-05).
- **For P1-06:** implement `DocumentPipeline` (`app/services/ingestion_service.py`) and pass it into `ingest_submission(pipeline=...)` from the task. It receives `LocalSubmissionFile`s (temp paths are valid only during the call) and a session: persist `submission_pages`/`documents` there **without committing**. Return `readable_pages` so `ERR_NO_READABLE_TEXT` works. Use upserts on the unique keys, because re-runs happen.
- **For P1-11:** register `loanlens.workflow.run_analysis` (`app/core/task_names.ANALYSIS_TASK`). Ingestion already enqueues it, and the worker currently drops the message as unregistered.
- Fixed along the way:
  - **D-037 (retry):** retry used to do nothing for a FAILED submission and could pick an open upload;
  - **D-038 (`populate_existing` on locking reads):** a locked re-read could keep stale status;
  - the P1-04 integration test `test_in_review_list_orders_tier_desc_then_oldest_first` inserted `analysis_runs` without the NOT NULL `submission_id`. It had never run (skipped without a DB) and is now fixed.
- Not verified: the presigned POST against real MinIO/S3 (image unavailable here). Do one manual upload with docker-compose MinIO.
- D-039 (supersede every older version; deleting a file removes its row) is a default — confirm with the user.
_Nothing half-done._

**Review of P1-04 (2026-12-02, Claude):**
- Verified on real Postgres 15: **20/20 end-to-end checks pass**. Details are in M03 §7a; highlights are the concurrent-decision race (exactly one winner) and IN_REVIEW ordering across cursor pages.
- Fixed:
  1. **PATCH was not audited** (R-14). Added `APPLICATION_UPDATED` (old → new per changed field, none for a no-op) with migration `20261202_0900` (D-036). Downgrading is refused once such events exist (by design).
  2. **Any IntegrityError was reported as `ERR_DUPLICATE_EXTERNAL_REF`.** It is now mapped only for the external_ref constraint; other errors are 500. The mocked test was updated to a realistic Postgres message, and a test was added for the non-duplicate case.
- **Follow-ups (not bugs yet):**
  - wire `_emit_status_webhook` after commit via Celery in P1-11/P1-12 (M13 §4.4);
  - retry enqueues a task that P1-05 implements.
_Nothing half-done._

**P1-04 handoff notes (2026-12-02):**
- For P1-05: call `application_service.transition(db, application_id, to, actor=..., reason=...)` for every `LoanApplication` status change (do not mutate `app.status` directly) and keep `enqueue_submission_processing(submission_id)` pointing at the Celery ingestion task (`"loanlens.ingestion.process_submission"`).
- Real-Postgres integration tests (`test_applications_postgres.py`, `test_audit_postgres.py`, `test_policy_sync_postgres.py`) were skipped in this offline run because `TEST_DATABASE_URL` was not set; run them when a Postgres container is available.

**P1-03 handoff notes (2026-12-01, Claude):**
- Verified beyond unit tests:
  - both real-Postgres tests pass in a Postgres 15 container;
  - the policy lifecycle works: insert → no-op → "changed without version bump" refused → v1.1.0 activated → rollback re-activates v1.0.0, and the audit chain stays intact;
  - a real app startup (`TestClient` lifespan) against that DB loads and syncs both profiles, and `/api/v1/policies` serves them;
  - an invalid profile stops startup with a readable message.
- For P1-04: use `policy_service.get_active_profile(db, key)` → `(row, spec)` and validate `requested_amount`/tenure against `spec.ticket_size` / `spec.tenure_months` (raise `TicketOutOfRangeError`).
- For P1-09/P1-10: metric keys and finding codes **must** come from `app/engine/catalogue.py`; profiles are validated against it.
- For P1-11: the new graph should call `evaluate_tier(findings, metrics, spec)` and store `tier`, `reasons` and `final_severities`. The legacy `run_risk_tiering` stays until then.
- Fixed along the way (D-035): the LangGraph checkpointer URL ignored `POSTGRES_SSL`, so outside dev the app could not start against docker-compose's non-SSL `db`.

**Review of P1-02 (2026-12-01, Claude):**

Mechanics verified independently on 50 generated cases (pdfplumber over the real PDFs):
- every ground-truth transaction amount appears on its stated page;
- running balances chain;
- verified revenue recomputes exactly;
- no real bank names;
- per-document files are present;
- deterministic.

The **answer keys were inconsistent with the example policy thresholds**, which would have made the P1-13 evaluation score a correct system as wrong. All fixed in `synth/ledger_sim.py`:
1. **OWNER_CAPITAL_INFLATION** planted a revenue mismatch and high non-operating credits, but the shortfall was only 7–11% (threshold 15%) and the non-op ratio 0.07–0.11 (threshold 0.25). Resized to 40–60% of window revenue, giving a shortfall of 28–35% and a non-op ratio of 0.28–0.35.
2. **ROUND_TRIPPING** planted a revenue mismatch with only a 6–9% shortfall. Resized to 25–40%, giving 21–29%.
3. **CASH_HEAVY**: the 50% shortfall fires a revenue mismatch that wasn't listed. It is now expected as incidental.
4. **HIDDEN_EMI** always listed a FOIR breach as incidental, but only about 1 in 5 cases actually exceeds 0.50. Incidentals are now computed, not hard-coded.
5. **MISSING_DOCUMENT** omits the bank statement but listed full bank metrics. The metrics are now `null`, with "income not computable" and "insufficient history" expected as incidental.
6. **Bounce charges** were labelled `BANK_CHARGES`; M07 rule 1 says `BOUNCE_RETURN`. Fixed, and `bounce_count` still counts returns only.
7. Metric keys `cash_deposit_share` and `months_covered` renamed to the M08 names `cash_deposit_ratio` and `window_months`. Added `non_operating_credit_ratio`, `proposed_emi`, `foir_ratio`, `average_daily_balance` and `top_customer_concentration_ratio`.

New mechanism: `_derive_metrics` + `_expected_findings` compute which findings the system should raise, using `EXAMPLE_THRESHOLDS` (which mirror M09/M11). Generation **fails loudly** if a planted finding wouldn't fire. **P1-03 follow-up:** make `EXAMPLE_THRESHOLDS` read the real `working_capital_small.yaml`. 33 regression tests were added in `tests/unit/test_synth_generator.py`. M16 §6 documents the rules.

**Review of P1-01 (2026-12-01, Claude):**
- Verified on a real Postgres 15 container:
  - `alembic upgrade head` → `downgrade 20261201_1845` → `upgrade head` all succeed;
  - `alembic check` → "No new upgrade operations detected", so the ORM models match the migrations exactly;
  - the constraints work: one active profile version, one active analysis run, unique aggregate metric despite a NULL `period`, status/amount CHECKs, ON DELETE RESTRICT.
- Fixed `LoanApplicationCreate` (`app/domain/models.py`) to meet M03 §4.1. It used to accept all of the following; each is now rejected:
  - float money and float rates;
  - money with more than 2 decimals (Postgres would silently round it);
  - an interest rate ≥ 1 (e.g. "16.5" meaning 16.5%);
  - a PAN that doesn't match GSTIN characters 3–12;
  - whitespace-only names (now `str_strip_whitespace`).
- Added 8 regression tests in `tests/unit/test_domain_models.py`.
- Not changed, optional later: no CHECK on `submission_files.content_type` or on `documents.page_start <= page_end`, and no 1–4 CHECK on `analysis_runs.risk_tier`. The services validate these (P1-05, P1-06, P1-11). Add DB CHECKs in a later migration if wanted.

**Review of P0-04…P0-06 (2026-12-01, Claude):** code verified (197 passed). Follow-ups applied:
- `LANGCHAIN_TRACING_V2` default changed to `"false"` in `app/core/config.py`, as D-026 requires (it was `"true"`; only `.env.example` had false).
- `CURRENT_STATE.md` §1–§7 + header + §9 rewritten to match the post-Phase-0 code (endpoints and roles, mandatory human gate, background workflow, v2 audit, config).

Known minor items, not blocking:
- `route_proposal` in `app/services/workflow.py` is no longer wired into the graph. It is still imported by `tests/unit/test_risk_tiering.py`; it goes away with the legacy graph in P1-14.
- `GET /workflows/{thread_id}/pending-proposal` returns `pending` for unknown thread ids, so you can't tell those apart from not-yet-started runs. Acceptable for the legacy flow, replaced by analysis runs in P1-11.
- `LANGCHAIN_PROJECT` default is still `governance-ai-pipeline` (M01 says `loanlens`). Changing it renames the LangSmith/MLflow project, so ask the user first.
- Ruff `F821` at `app/worker.py:221` is a false positive: the closure runs inside the `except` block while `e` is still bound.

**Review of P0-01…P0-03** — findings fixed on 2026-12-01:
1. Recreated the empty `migrations/versions/20261201_1845_add_reviewers.py`: `pk_reviewers`, `uq_reviewers_email` (the name `reviewer_service.create_reviewer` relies on), `uq_reviewers_api_key_prefix`, `ck_reviewers_role`, `ix_reviewers_role_active`, `is_active` default true. The ORM model in `app/repositories/reviewers_repo.py` now declares the same constraints in `__table_args__`.
2. `tests/integration/test_audit_postgres.py`:
   - sets the Windows selector event loop;
   - resets the whole `public` schema before migrating, but refuses to run unless the DB name contains "test";
   - passes the tamper JSON as a bound parameter, because a literal `:true` inside `text()` was being parsed as a bind parameter.
3. Removed the dead `app/core/security.py` and `tests/unit/test_security.py` (−3 tests). The `ADMIN_API_KEY` setting is kept, optional, per M02 status (until P1-14).
4. `app/main.py`: admin bootstrap now runs separately after the DB check and logs an explicit error, hinting at `alembic upgrade head`, if it fails.
5. API_SPEC `/health` now documents `"status":"ok"`, matching the code and tests.

**How to run the real-DB test locally (Windows):**
```
docker run -d --rm --name loanlens_pg -e POSTGRES_USER=test -e POSTGRES_PASSWORD=test -e POSTGRES_DB=loanlens_test -p 55432:5432 postgres:15-alpine
# PowerShell: set POSTGRES_HOST=localhost POSTGRES_PORT=55432 POSTGRES_USER=test POSTGRES_PASSWORD=test POSTGRES_DB=loanlens_test POSTGRES_SSL=disable
$env:TEST_DATABASE_URL="postgresql+psycopg://test:test@localhost:55432/loanlens_test"; uv run pytest tests/integration/test_audit_postgres.py
```
Also verified once by script against that container: `alembic upgrade head` applies all 3 revisions. M02 on a real DB:
- bootstrap creates an admin and is idempotent;
- authentication works;
- creating a reviewer works, and a duplicate email gives `ERR_INVALID_STATE`;
- rotation invalidates the old key;
- the last admin is protected;
- the audit chain stays intact.

Known, not fixed: `app/main.py` has 34 pre-existing Ruff errors (imports after the Windows patch by design, long lines). Leave them until a task touches that code (R-21).

Things the next agent should know:
- The working tree has many **uncommitted changes and untracked files made by the user before the docs existed** (see `git status`). Do not revert or delete them (R-21). Ask the user whether to commit them before you start, so your changes are reviewable separately.
- Root `ROADMAP.md` and `PROJECT_GUIDE.md` from an earlier session were moved into this folder (`docs/ROADMAP.md`, `docs/CURRENT_STATE.md`) and the root copies removed.
- 2026-12-01 (later): intake redesigned — two upload modes (combined PDF or labelled per-document files, mixable; carry-forward) and image support via LLM vision with a verbatim-only rule (D-031, D-032; R-09 exception). New task P1-15. New file `END_TO_END_FLOW.md`.

## Open questions for the user
| # | Question | Needed before | Recommendation |
|---|---|---|---|
| Q-1 | Confirm D-014: a new submission (e.g. adding a missing document via carry-forward) while `IN_REVIEW` replaces the current analysis; decided applications are immutable. (User answered with the upload-mode design, D-031; this rule itself is not yet explicitly confirmed.) **Implemented this way in P1-05**, together with D-039. | P1-11 | Accept |
| Q-2 | Confirm D-024: roles ADMIN / UNDERWRITER / INTAKE; the creator of an application cannot decide it. | P0-03 | Accepted ("Proceed" 2026-12-01) |
| Q-3 | Confirm D-012 reading: every application (even tier 1) goes to a human. | P0-05 | Accepted ("Proceed" / next steps 2026-12-01; mandatory human_gate enforced in P0-05) |
| Q-4 | Commit the existing uncommitted work before Phase 0 starts? | P0-01 | Resolved — user chose to proceed directly on existing working tree (2026-12-01) |
| Q-6 | Confirm D-030 conservative revenue rules (unclassified and cash credits not counted as revenue by default; FOIR uses the highest EMI figure). | P1-09 | Accept |

## Done
| Date | Task | Summary |
|---|---|---|
| 2026-12-05 | P1-14 | Retired legacy modules (`routes.py`, `workflow.py`, `workflow_service.py`, `document_service.py`, `parser.py`, `prompts.py`, `schemas.py`), legacy tasks, `AuditService`, `ADMIN_API_KEY`, and 11 legacy test files (kept read-only ORM definitions per D-023); fixed `migrations/env.py` URL override and `decision_service.submit_decision` lock release before Celery enqueue; added `tests/integration/test_phase1_e2e.py`; rewrote `CURRENT_STATE.md`. |
| 2026-12-04 | P1-15 | Enabled JPEG/PNG image uploads + Pillow validation/normalization (`IMAGE_MIN_SIDE_PX=800`), added `app/prompts/vision.py` and `app/splitter/vision.py` (with checksum+page+prompt cache and NIM `nvidia/nemotron-3.5-super-vl-120b-a12b` multimodal support, D-057), added `synth/docs/image_render.py` (`--images-ratio`, D-058), updated `eval/run.py` checksum handling & vision metrics (`SC-11=1.0000`), and added `tests/unit/test_vision.py`. |
| 2026-12-04 | P1-13 | Built M15 evaluation harness (`eval/{run,metrics,report}.py`) measuring `SC-1`–`SC-11` in stub and real LLM modes (in-memory and DB-backed with `SC-10` audit chain + tamper check), saved Markdown/JSON reports in `eval/reports/`, and added unit tests in `tests/unit/test_eval_harness.py`. |
| 2026-12-04 | P1-12 + FQ-1 | Decisions, Credit Memo & Review Package (`M13`, `FQ-1`): `GET /auth/me`, Review Package & read endpoints (`/review`, `/manifest`, `/metrics`, `/findings`, `/transactions`, `/pages/{n}`, `/memo`), deterministic Draft & Final Markdown Credit Memo (`app/services/memo.py`, `content_hash`), SoD `POST /decision` -> `202` + `resume_analysis`, signed HMAC webhooks (`app/services/webhooks.py`, `app/tasks/webhooks.py`), `tests/unit/test_{memo,webhooks,review_package}.py` + `tests/integration/test_reviews_and_auth_api.py`. |
| 2026-12-04 | FQ-1 + P1-12 | Caller identity endpoint (`GET /api/v1/auth/me`) + Decisions, Review Package, Credit Memo v1 & Signed Webhooks (M02, M13):
- `app/api/routers/auth.py` + `serialize_reviewer()` in `app/services/reviewer_service.py` (shared with `admin.py`);
- `app/api/routers/reviews.py` + `app/services/review_package.py`: `/applications/{id}/{review,manifest,metrics,findings,transactions,pages/{page_number},memo,decision}` with `?analysis_run_id=`, keyset cursor pagination, strict Pydantic `DecisionSubmitRequest`, `RATE_LIMIT_DECISION="30/minute"`;
- `app/services/memo.py`: deterministic Markdown Credit Memo v1 (Indian `Decimal` INR formatting, zero LLM numbers, citations, Draft on `evaluate_policy`, Final `version + 1` on `record_decision`, `memo_hash` in `DECISION_RECORDED` audit event);
- `app/services/decision_service.py`: `submit_decision` enforcing D-024 SoD, `IN_REVIEW`, `ERR_STALE_ANALYSIS` (409), `ERR_COMMENTS_REQUIRED` (422), Celery `resume_analysis` enqueue -> `202 Accepted`;
- `app/services/webhooks.py` + `app/tasks/webhooks.py`: HMAC-SHA256 signed Celery webhooks (`10s` timeout, `30/120/600`s retries) dispatched after commit on `IN_REVIEW`, `REFERRED_FOR_SANCTION`, `REJECTED`, `FAILED`;
- tests: `test_memo.py` (4), `test_webhooks.py` (4), `test_review_package.py` (5), `test_reviews_and_auth_api.py` (15); full suite `678 passed, 32 skipped`. |
| 2026-12-03 | P1-11 | Workflow v2 (M12):
- LangGraph graph with linear nodes, supersede exits, a SYSTEM finding per failed analysis node, and human gate via `interrupt()`;
- run lifecycle (`start_analysis_run`, pinned profile, `fail_run`);
- tiering → run AWAITING_DECISION + application IN_REVIEW + `ANALYSIS_STARTED`/`ANALYSIS_COMPLETED` audit;
- decision core (`check_decider`, idempotent `record_decision` → terminal status, run COMPLETED, `DECISION_RECORDED`);
- Celery `run_analysis` (retries continue the same checkpointed run) and `resume_analysis`;
- tests: `tests/unit/test_workflow_v2.py` (16), `tests/integration/test_workflow_postgres.py` (6). |
| 2026-12-02 | P1-10 | Reconciliation (M09), Phase-1 codes:
- declared vs proven (revenue mismatch/understated, undisclosed EMI);
- banking behaviour (non-operating, owner capital, loan disbursal, cash, bounces, round trips, negative days, low ABB, volatility, concentration, insufficient history, period gap);
- policy (FOIR, income not computable);
- identity (PAN/GSTIN from identity documents, account-holder name);
- completeness/quality (missing required, unknown/image-only pages, type mismatch, duplicate/invalid files, extraction partial/failed, balance-check failures, high unclassified);
- citations, neutral templates, profile thresholds and overrides; RULE findings stored per run;
- tests: `tests/unit/test_reconciliation.py` (49), `tests/integration/test_reconciliation_postgres.py` (2). |
| 2026-12-02 | P1-09 | Financial engine — bank metrics (M08):
- window of full months;
- monthly credit series, verified revenue (mean/median), volatility, non-operating, cash and unclassified ratios, trend;
- EMI detection (amount clusters + 25–35-day chains), amortised proposed EMI (prec 28), existing EMI used, FOIR;
- bounces/charges, ADB/minimum/negative days (combined accounts), ABB-to-EMI, round trips, top-customer concentration, balance-check ratio;
- `metrics_service` builds input from the DB and stores rounded metrics;
- `BOUNCE_CHARGE` tag fixed;
- tests: `tests/unit/test_metrics_engine.py` (24), `tests/integration/test_metrics_postgres.py` (1), and 7 new tag tests. |
| 2026-12-02 | P1-08 | Transaction classifier (M07):
- rule table (bounce, interest, cash, self cheque, tax with bank-charge guard, self transfer via fuzzy own-name match, bank charges);
- LLM pass in batches with short ids, amount bands, masked narrations, fixed labels, direction/confidence/id validation, failure → UNCLASSIFIED/NONE;
- consistency count;
- idempotent per-run upsert of `transaction_classifications`;
- settings `CLASSIFIER_*`;
- tests: `tests/unit/test_classifier.py` (38), `tests/integration/test_classifier_postgres.py` (1). |
| 2026-12-02 | P1-07 | Bank statement extractor (M06):
- `app/extractors/common.py`: `parse_amount`, `parse_date`, `mask_account`, issue model;
- `bank_tables.py`: synonym column mapping, structural header fallback, word-position and ruled readers;
- `bank_statement.py`: metadata, row assembly, direction parsing, newest-first, running-balance check with swap detection, status by profile thresholds, counterparty key, rule tags, issue capping, overlap de-dup;
- `app/prompts/column_mapper.py` (digits masked);
- `document_pipeline.py`: extraction, crash isolation, idempotent `bank_transactions` upserts, stale-row cleanup;
- tests: `tests/unit/test_bank_extractor.py` (87), `tests/integration/test_bank_extraction_postgres.py` (5). |
| 2026-12-02 | P1-06 | Document splitter & verifier (M05):
- `app/splitter/rules.py`: M05 §4.2 signal table, deterministic score/confidence;
- `llm_fallback.py`: batched, truncated, validated; failure → UNKNOWN;
- `grouping.py`: context smoothing, per-file runs with account/period/AY/FY boundary keys, deterministic document ids;
- `verify.py`: labelled-file verification (agree / WHOLE_FILE / EXTRA_DOCUMENT);
- `split.py`: duplicates + manifest + completeness against the profile's `required_documents`;
- `page_text.py`: pdfplumber layout text, image-only detection;
- `app/services/document_pipeline.py`: idempotent upserts of `submission_pages`/`documents` + extraction status, wired as the ingestion default;
- settings `SPLITTER_*`;
- tests: `tests/unit/test_splitter.py` (35), `tests/integration/test_splitter_postgres.py` (4). |
| 2026-12-02 | P1-05 | Submission intake + ingestion skeleton (M04):
- `app/api/routers/submissions.py`: open (carry-forward), presigned file, dev multipart upload, delete file, complete, list, get;
- `app/services/submission_service.py`: one open submission per application under an application row lock; PDF only until P1-15; file limit; HEAD checks before locking; supersede older versions + active run with audit; application transitions; enqueue;
- `app/services/ingestion_service.py` + `app/tasks/ingestion.py`: per-file validation codes, checksums, page numbering, set checksum, `SUBMISSION_RECEIVED`/`PROCESSED`/`FAILED`, stub document pipeline, analysis enqueue, retries then `mark_failed`, temp cleanup;
- `app/core/storage.py`: `generate_presigned_upload`, `head_object`, `put_object`, `download_to`. `app/core/config.py`: M04 settings + upload/complete/read rate limits;
- `retry_application` reworked (D-037); `populate_existing` on locking reads (D-038);
- tests: `tests/unit/test_submissions.py` (18), `tests/integration/test_submissions_postgres.py` (10), and the retry tests in `test_applications.py` updated (+1). |
| 2026-12-02 | P1-04 | Applications API (M03):
- `app/domain/models.py`: added `LoanApplicationPatch`, `SubmissionSummary`, `AnalysisRunSummary`, `DecisionSummary`, and `ApplicationView` (Decimal money/ratio strings);
- `app/repositories/applications_repo.py`: added `get_application_by_id_for_update` (`SELECT ... FOR UPDATE`), `list_applications` (with latest `AnalysisRun.risk_tier` join via `DISTINCT ON`, `min_tier`, `IN_REVIEW` sort by `risk_tier DESC, created_at ASC`, keyset cursor pagination), and batch summary queries (`get_latest_submissions_for_apps`, `get_latest_runs_for_apps`, `get_decisions_for_apps`);
- `app/services/application_service.py`: implemented `ALLOWED_TRANSITIONS` + `transition()`, `create_application()` (validates `policy_service.get_active_profile(db, key)` `ticket_size`/`tenure_months` raising `TicketOutOfRangeError`, duplicate `external_ref` -> `409`, emits `APPLICATION_CREATED`), `get_application_view()`, `list_applications_view()` (`INTAKE` scoped to own), `patch_application()` (`DRAFT` only + PAN/GSTIN cross-check + policy bounds), `retry_application()` (`FAILED` -> `PROCESSING` + re-enqueue), and signed webhook helper `_emit_status_webhook()`;
- `app/api/routers/applications.py` + `app/main.py`: mounted `/api/v1/applications` endpoints (`POST`, `GET`, `GET /{id}`, `PATCH /{id}`, `POST /{id}/retry`), allowed `PATCH` in CORS, added `WEBHOOK_URL`, `WEBHOOK_SECRET`, and `RATE_LIMIT_CREATE_APPLICATION` to `app/core/config.py`;
- tests: `tests/unit/test_applications.py` (67 passed), `tests/integration/test_applications_postgres.py` (2, requires `TEST_DATABASE_URL`). |
| 2026-12-01 | P1-03 | Policy engine (M11):
- `app/engine/catalogue.py`: M08 metric keys and M09 finding codes;
- `app/engine/policy.py`: strict profile schema (unknown keys, floats and inverted ranges rejected), declarative conditions (metric/finding forms, all/any, depth ≤ 3, no eval), and `evaluate_tier` (overrides, severity→tier, rule floors, SYSTEM floor 3, ordered reasons, `not_evaluable_metrics`);
- `app/services/policy_service.py`: load + validate the YAML directory, snapshot to `policy_profiles` with hash/version rules, `POLICY_PROFILE_LOADED` audit;
- startup hook in `app/main.py`; `GET /policies`, `GET /policies/{key}`;
- example profiles `working_capital_small.yaml` and `term_loan_mid.yaml`;
- the synth generator now reads its thresholds from the profile;
- tests: `test_policy_engine.py` (42), `test_policy_service.py` (8), `test_policy_sync_postgres.py` (real DB), plus a config test. |
| 2026-12-01 | P1-02 | Built M16 synthetic data generator v1 (`synth/{personas,ledger_sim,ground_truth,generate}.py`, `synth/layouts/bank_layouts.py` L1-L4 dev + L5-L6 held-out, `synth/docs/builders.py` combined shuffled PDF + per-doc files), added `reportlab` dev dep (`BUG-16`), generated `synth/output/dev_v1` (50 cases, seed 42), and added `tests/unit/test_synth_generator.py`. |
| 2026-12-01 | P1-01 | Completed `app/domain/enums.py` and added pure Pydantic domain models in `app/domain/models.py`; created Phase-1 ORM models & SQL repositories (`policies_repo.py`, `applications_repo.py`, `submissions_repo.py`, `documents_repo.py`, `transactions_repo.py`, `analysis_repo.py`, `decisions_repo.py`); added Alembic migration `20261201_2255` for all 13 Phase-1 tables; added unit tests `test_domain_models.py` and `test_phase1_repos.py`. |
| 2026-12-01 | P0-06 | Moved `/workflows/start` to background Celery `run_workflow_task` returning `202 {thread_id}` (`BUG-08`); shared checkpointer pool in `app.state.checkpointer` and per Celery worker process with `MemorySaver` restricted to `dev`/`test` (`BUG-14`); restricted `get_document_evidence()` to `status == 'COMPLETED'` (`BUG-09`); added eager-Celery tests in `tests/unit/test_workflow_background.py`. |
| 2026-12-01 | P0-05 | Removed tier 1-2 `execute` bypass in `app/services/workflow.py` (every run passes `human_gate`, D-012); validation and LLM failures record `SYSTEM` anomalies and force tier >= 3 (`BUG-05`, `BUG-07`); removed `interrupt_before` in favor of `interrupt()` only (D-022); verified with `MemorySaver` in `tests/unit/test_workflow_safety.py`. |
| 2026-12-01 | P0-04 | Validated `APP_ENV` and `LLM_PROVIDER` (`openai|anthropic|nvidia|mock`; removed `gemini`; `mock` and missing keys rejected outside `dev`/`test`), updated `ANTHROPIC_MODEL` default to `claude-sonnet-5-5` (`BUG-18`), added `app/services/llm.py` (`get_llm`, `llm_identity`, `llm_retry`), and added unit tests in `tests/unit/test_config_llm.py`. |
| 2026-12-01 | P0-03 | Implemented M02 Identity & Access: `reviewers` migration (`20261201_1845`), `app/repositories/reviewers_repo.py`, `app/services/reviewer_service.py` (`ll_` key gen, SHA-256 + prefix lookup, rotation, last-admin guard, idempotent bootstrap, segregation of duties, audit events), `app/api/deps.py`, `app/api/routers/admin.py`, replaced `verify_api_key` in all routes, and added unit/HTTP tests. |
| 2026-12-01 | P0-02 | Implemented v2 `audit_events` ledger (`migrations/versions/20261201_1835_add_audit_events.py`, `app/repositories/audit_repo.py`, `app/domain/enums.py`, `app/services/audit_service.py` canonical JSON + `append_event` + `verify_events_chain`, `app/api/routers/audit.py`), wired legacy `resume()` to emit `DECISION_RECORDED`, and added unit + `@pytest.mark.postgres` tests. Note: `/applications/{id}/audit` takes a UUID; legacy resume emits `application_id=None` with `borrower_id` in payload until M03. |
| 2026-12-01 | P0-08 | Added Ruff config (`pyproject.toml`, line-length 100, rules E/F/I/B/UP), moved `pytest`/`pytest-asyncio` to dev group (`BUG-21`), consolidated `pytest.ini` into `pyproject.toml`, updated `Dockerfile` (`--no-dev`) and `.gitignore` (`*.sqlite`, `synth/output/`, `!.env.example`). |
| 2026-12-01 | P0-09 | Added `.env.example`, `app/core/errors.py` (`LoanLensError` hierarchy), `app/api/errors.py` (error envelope + `RateLimitExceeded`), `/health` liveness vs `/ready` readiness, and updated `docker-compose.yml` (`depends_on`, worker `uploads/`, Redis/MinIO env). |
| 2026-12-01 | P0-07 | Added Alembic (`migrations/`, `alembic.ini`), baseline revision `20261201_1820` for legacy schema + trigger, replaced `init_db()` DDL with `SELECT 1`, documented `alembic upgrade`/`stamp` in `README.md`. |
| 2026-12-01 | P0-01 | Renamed project to LoanLens (`README.md` pointing to `docs/README.md`, FastAPI `title="LoanLens API"`, `pyproject.toml` description) + title test. |
| 2026-12-01 | Cleanup | Deleted root clutter with user approval (D-033): `bandit.json`, `celery_backend.sqlite`, `celery_broker.sqlite`, `debug_thread.py`, `test_celery_hang.py`. |
| 2026-12-01 | Docs | Intake redesign (D-031 two upload modes, D-032 images via LLM vision), `END_TO_END_FLOW.md`, kickoff prompt in `README.md`. |
| 2026-12-01 | Docs | Created `docs/` documentation set (rules, standards, vision, architecture, data model, API, roadmap, module specs M01–M16, decisions, glossary, current state). |

## Dependencies added
| Date | Package | Group | Reason |
|---|---|---|---|
| 2026-12-04 | `pillow` | runtime | P1-15 JPEG/PNG dimension validation, EXIF normalization, image downscaling, and synthetic image generation |
| 2026-12-01 | `reportlab` | dev | P1-02 synthetic PDF generation (`synth/`) + resolves `BUG-16` |
| 2026-12-01 | `pyyaml` | runtime | P1-03 policy profiles are YAML. It was already installed transitively; now declared explicitly because `app/` imports it (R-22) |
| 2026-12-01 | `ruff` | dev | P0-08 linter/formatter (`E,F,I,B,UP`, line-length 100) |
| 2026-12-01 | `alembic` | runtime | P0-07 schema migrations replacing `init_db()` inline DO-blocks |

## Evaluation results
| Date (UTC) | Dataset | Cases / Mode / Model | Prompt Versions | Key SC Results | Report |
|---|---|---|---|---|---|
| 2026-12-07T03:04:41Z | `test_v1` (held-out L5–L6, 30% scanned, `594ab355…`) | 200 / `stub` (rules only, no LLM) | `splitter:v1.0.0`, `column_mapper:v1.0.0`, `classifier:v1.0.0`, `vision:v1.0.0` | `SC-2=0.9471` [0.9387–0.9552] (1,549 text pages), `SC-3=1.0000` [0.9715–1.0000] (20,294 rows), `SC-4=0.0214` (no LLM classifier), `SC-5=0.5979` [0.5181–0.6862], `SC-6=0.1565` [0.1279–0.1876], `SC-7/8/9=1.0000`; image pages unread (no vision in stub); ₹0 | [20261207T030441Z_test_v1.md](../eval/reports/20261207T030441Z_test_v1.md) |
| 2026-12-05T01:31:43Z | `dev_v1` (DB `loanlens_eval`, `postgres-sc10-check`) | 3 / `stub` | `splitter:v1.0.0`, `column_mapper:v1.0.0`, `classifier:v1.0.0`, `vision:v1.0.0` | `SC-1=29.010s`, `SC-2=0.9737`, `SC-7=1.0000`, `SC-8=1.0000`, `SC-9=1.0000`, **`SC-10=1.0000` (chain + tamper PASS)** | [20261205T013322Z_dev_v1.md](../eval/reports/20261205T013322Z_dev_v1.md) |
| 2026-12-04T19:56:44Z | `vision_v1` (`--images-ratio 1.0`, `vision-live-3-fixed`) | 3 / `real` (`nvidia` / `nvidia/nemotron-3.5-super-vl-120b-a12b`) | `splitter:v1.0.0`, `column_mapper:v1.0.0`, `classifier:v1.0.0`, `vision:v1.0.0` | `SC-1=72.615s`, **`SC-4=1.0000`** (0 mismatches), `SC-6=0.5000` (`1.0000` excl. Phase-2 GST/ITR), `SC-7=1.0000`, `SC-8=1.0000`, `SC-9=1.0000`, **`SC-11=1.0000`** | [20261204T195944Z_vision_v1.md](../eval/reports/20261204T195944Z_vision_v1.md) |
| 2026-12-04T19:42:26Z | `dev_v1` (`nvidia-super-vl-real-5`) | 5 / `real` (`nvidia` / `nvidia/nemotron-3.5-super-vl-120b-a12b`) | `splitter:v1.0.0`, `column_mapper:v1.0.0`, `classifier:v1.0.0` | `SC-1=53.057s`, **`SC-2=1.0000`**, **`SC-3=1.0000`**, **`SC-4=0.9903`**, `SC-5=0.8333`, `SC-6=0.3750` (`1.0000` excl. Phase-2 GST/ITR), `SC-7=1.0000`, `SC-8=0.8000`, `SC-9=1.0000` | [20261204T194602Z_dev_v1.md](../eval/reports/20261204T194602Z_dev_v1.md) |
| 2026-12-04T19:29:36Z | `dev_v1` (`baseline-50`) | 50 / `stub` | `splitter:v1.0.0`, `column_mapper:v1.0.0`, `classifier:v1.0.0` | `SC-1=1.222s`, `SC-2=0.9554`, **`SC-3=1.0000`**, `SC-4=0.0250` (stub), `SC-5=0.8000`, `SC-7=1.0000`, `SC-8=1.0000`, `SC-9=1.0000` | [20261204T193017Z_dev_v1.md](../eval/reports/20261204T193017Z_dev_v1.md) |

## Exceptions to rules
_None._ (If the user tells you to deviate from a rule, record it here with date and scope.)
