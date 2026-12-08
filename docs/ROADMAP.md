# ROADMAP.md — Phases, Tasks and Acceptance Criteria

> Every task has an ID (`P<phase>-<nn>`), the module(s) it touches, what to build, and acceptance criteria (AC). A task is DONE only when R-24 holds. Track status in [PROGRESS.md](PROGRESS.md), not here. IDs are stable; **execution order is given per phase** and is not always numeric.
> Sizes: S (≤1 day), M (2–4 days), L (1–2 weeks) for one developer with AI help — rough guides only.

---

## Phase 0 — Foundation (make the governance claims true)
**Execution order:** P0-01 → P0-07 → P0-09 → P0-08 → P0-02 → P0-03 → P0-04 → P0-05 → P0-06

### P0-01 Rename to LoanLens and point README to docs (S) — M01
- Update `README.md` (title, one-paragraph mission, "read `docs/README.md` first", run instructions), FastAPI `title`/`description`, `pyproject.toml` `description`. Keep package name `app`.
- AC: README describes LoanLens and links to `docs/README.md`; app title "LoanLens API"; tests green.

### P0-07 Alembic baseline (M) — M01
- Add Alembic (`uv add alembic`), `migrations/` with async env using `settings.sync_database_url` (or async engine), baseline revision that reproduces the **current** legacy schema exactly (`document_evidence`, `strict_audit_ledger`, trigger, pgcrypto).
- `init_db()` no longer runs DO-block migrations; startup runs nothing destructive. Document `uv run alembic upgrade head` in README.
- AC: fresh DB → `alembic upgrade head` → legacy app works; existing DB → `alembic stamp <baseline>` documented; tests green.

### P0-09 Platform hygiene: `.env.example`, compose, `/ready`, error envelope (M) — M01
- Create `.env.example` with every setting (M01 §5), fake values only.
- Compose: `api` `depends_on` db/redis/minio (healthy); worker mounts `uploads/`; set `CELERY_*` to Redis and `S3_ENDPOINT_URL` to MinIO in compose env.
- `/health` = liveness only; new `/ready` checks DB + storage + reports checkpointer type.
- `app/core/errors.py` (`LoanLensError`) + `app/api/errors.py` handlers producing the error envelope (API_SPEC §3), including `RateLimitExceeded` → `ERR_RATE_LIMITED`.
- AC: BUG-12, BUG-15 fixed; `docker compose up` brings the stack up healthy; error responses match the envelope; tests for handlers.

### P0-08 Tooling and repo hygiene (S) — M01
- Add Ruff config (`pyproject.toml`, line length 100, rules E,F,I,B,UP) and `uv add --dev ruff`; move `pytest`, `pytest-asyncio` to the dev group (BUG-21).
- List root clutter (`bandit.json`, `celery_*.sqlite`, `debug_thread.py`, `test_celery_hang.py`) to the user and delete only with approval; add `*.sqlite` and `synth/output/` to `.gitignore`.
- AC: `uv run ruff check app tests` runs (fix only files touched later; don't mass-reformat — R-21); tests green.

### P0-02 Audit ledger v2 (L) — M14
- New `audit_events` table + trigger per M14 §3 (advisory lock, separators, payload hash, UPDATE/DELETE blocked).
- `app/services/audit_service.py`: `append_event()`, `canonical_json()`, `verify_chain()` mirroring the trigger exactly.
- Legacy resume path writes a `DECISION_RECORDED` event (in addition to the legacy row until Phase 1 removes it).
- Endpoints `/audit/verify`, `/applications/{id}/audit` (temporarily keyed by legacy borrower until M03 exists — document in PROGRESS).
- Tests: unit tests for canonical JSON and verifier; `@pytest.mark.postgres` test that inserts events via the real trigger and verifies, then tampers (direct UPDATE must fail; simulate tamper by disabling trigger in the test DB) and detects.
- AC: BUG-01, BUG-02, BUG-17, BUG-20 fixed; verify returns intact on clean data and pinpoints the first broken seq on tampered data.

### P0-03 Identity & access (M) — M02
- `reviewers` table, key generation (`ll_` + 40 random url-safe chars), SHA-256 hash, prefix lookup, constant-time compare, roles, bootstrap admin, admin endpoints, `get_current_reviewer` + `require_role(...)` dependencies; audit events for admin actions.
- Replace `verify_api_key` usage in routes; decisions record the real reviewer id.
- AC: BUG-10 fixed; tests for each role restriction, inactive key, rotation, bootstrap.

### P0-04 LLM provider configuration (S) — M01/M12
- Remove `gemini` from accepted values (D-020); validate `LLM_PROVIDER` ∈ {openai, anthropic, nvidia, mock}; `mock` allowed only when `APP_ENV` ∈ {test, dev}; missing key for the chosen provider → startup error outside test/dev.
- Update model defaults to current ids (verify ids against provider docs before choosing — R-04); record `llm_provider`/`llm_model` getter for audit.
- AC: BUG-03, BUG-18 fixed; tests for config validation.

### P0-05 Workflow safety in the legacy graph (M) — M12
- Every run goes to `human_gate` (D-012); remove auto-`execute` path for tier 1–2.
- LLM/validation failures add a system anomaly and force tier >= 3 (BUG-05, BUG-07); router never returns unregistered paths.
- Use only `interrupt()` (D-022); verify resume works with a test using `MemorySaver`.
- AC: tests prove: LLM failure → paused at human gate with tier >= 3; clean run → still pauses; resume APPROVED/REJECTED completes.

### P0-06 Run workflows in the background (M) — M12
- `POST /workflows/start` enqueues a Celery task and returns `202 {thread_id}`; status via pending-proposal endpoint.
- One shared checkpointer pool created at startup (API) and per worker process (Celery) instead of per request (BUG-14).
- Evidence lookup only uses `COMPLETED` rows (BUG-09).
- AC: BUG-08, BUG-09, BUG-14 fixed; tests with Celery `task_always_eager`.

**Phase 0 exit:** all Phase-0 bugs fixed, audit chain verified against real Postgres, real reviewer identities, no auto-approval path, tests green.

---

## Phase 1 — Application + document intake (both modes, images) + bank statement (core value)
**Execution order:** P1-01 → P1-02 → P1-03 → P1-04 → P1-05 → P1-06 → P1-07 → P1-08 → P1-09 → P1-10 → P1-11 → P1-12 → P1-13 → P1-15 → P1-14

### P1-01 Domain models, enums, repositories, migrations (M) — DATA_MODEL
- `app/domain/enums.py` (all enums in DATA_MODEL §1), domain Pydantic models, `app/repositories/*`, Alembic revisions for all Phase-1 tables (`loan_applications`, `submissions`, `submission_pages`, `documents`, `bank_transactions`, `transaction_classifications`, `policy_profiles`, `analysis_runs`, `analysis_metrics`, `findings`, `decisions`, `credit_memos`). Phase 2–3 tables are added in their phases.
- AC: migrations apply cleanly on a fresh DB; repository unit tests with mocked sessions; CHECK constraints for enums.

### P1-02 Synthetic data generator v1 (L) — M16
- Personas (M16 §3: at least CLEAN, OWNER_CAPITAL_INFLATION, HIDDEN_EMI, ROUND_TRIPPING, FREQUENT_BOUNCES, CASH_HEAVY, MISSING_DOCUMENT); application-form page; bank statements in **at least 6 distinct invented layouts** (M16 §5), 4 used in development and 2 held out; combined PDF with shuffled document order; ground-truth JSON.
- Add `reportlab` (dev dependency) and make the old script work or replace it (BUG-16).
- AC: `uv run python -m synth.generate --seed 42 --count 50` produces PDFs + ground truth deterministically; running balances in generated statements are arithmetically correct; held-out layouts are flagged in ground truth.

### P1-03 Policy engine + default profiles (M) — M11
- YAML schema (M11 §3) as Pydantic models, loader + validator, DB snapshot with content hash, rule evaluation, tier computation; two example profiles (`working_capital_small`, `term_loan_mid`) clearly labelled as examples.
- AC: invalid YAML fails startup with a clear message; table-driven tests for every operator, tier floor and severity mapping; boundary tests at exact thresholds.

### P1-04 Applications API (M) — M03
- Create/list/get/patch/retry endpoints, validation (PAN/GSTIN formats, ranges vs profile), state machine helper (`transition(application, to)`), audit `APPLICATION_CREATED`.
- AC: API_SPEC §2.2 behaviours incl. all error codes; state machine tests for every allowed and forbidden transition.

### P1-05 Submission intake (both upload modes, PDFs) + ingestion task skeleton (L) — M04
- Open submission, add files (presigned per file, optional `declared_doc_type`), delete file while open, carry forward, complete (HEAD checks), local upload flag, versioning, supersede logic (D-013, D-014, D-031). Celery task `loanlens.ingestion.process_submission`: per-file download → validate → checksum → page numbering → `set_checksum` → audit → call M05/M06 (stubs until P1-06/07) → `PROCESSED` → enqueue analysis. Images are rejected with `ERR_UNSUPPORTED_FILE_TYPE` until P1-15.
- AC: combined-only, one-by-one and mixed submissions work; per-file and per-submission failure codes per API_SPEC §3; idempotent re-run; tests with mocked storage and generated PDFs.

### P1-06 Document splitter & verifier (L) — M05
- Page text extraction, rule-based classifier, LLM fallback, grouping for unlabelled files, label verification for labelled files (`FND_DOC_TYPE_MISMATCH`), duplicate detection, manifest, completeness check, image-only page detection (vision comes in P1-15).
- AC: on the synthetic set, page classification accuracy >= 97% (SC-2) with LLM mocked by a deterministic stub in tests and measured with a real LLM in eval; every page belongs to exactly one document or is `UNKNOWN`.

### P1-07 Bank statement extractor (L) — M06
- Format-agnostic table extraction, header mapping (rules + LLM fallback), amount/date parsing, multi-line narration merge, running-balance validation, header metadata, counterparty key, deterministic rule tags (bounce, NACH/ECS, cash, UPI, NEFT/RTGS/IMPS, self-transfer hints).
- AC: on held-out layouts >= 98% of rows pass balance validation (SC-3); extraction tests on generated fixtures; documents with < 98% passing rows get extraction_status `PARTIAL` (< 90% → `FAILED`), and both produce findings (M06 §3.1 step 8).

### P1-08 Transaction classifier (M) — M07
- Rule pass first, then LLM batches of 50 with fixed labels and confidence; `UNCLASSIFIED` below threshold; persisted per analysis run.
- AC: accuracy >= 95% on the eval set with a real LLM (SC-4); unit tests with stubbed LLM; invalid labels dropped and counted.

### P1-09 Financial engine — bank metrics (M) — M08
- All bank metrics in M08 §4 (Phase-1 subset), EMI detection, round-trip detection, proposed EMI amortisation, FOIR.
- AC: table-driven tests with hand-computed expected values, including empty months, single transaction, negative balances.

### P1-10 Reconciliation — bank, completeness, basic identity (M) — M09
- Phase-1 finding codes (M09 §5): declared vs bank revenue, declared vs detected EMI, non-operating share, cash share, bounces, round-trips, balance-check failures, missing documents, unclassified share, image-only pages, PAN/GSTIN mismatch where available.
- AC: each code has a test that triggers it and one that doesn't; every finding has citations.

### P1-11 Workflow v2 (L) — M12
- New graph (ARCHITECTURE §3.3) run by `loanlens.workflow.run_analysis`; analysis run lifecycle; system findings on node failure; human gate via `interrupt()`; resume task.
- AC: end-to-end on a synthetic application reaches `IN_REVIEW` with findings, metrics, tier; node failure test reaches `IN_REVIEW` with `FND_SYS_*` and tier >= 3.

### P1-12 Decision, review package, memo v1 (M) — M13
- `/review`, `/decision`, decision validation rules, `REFERRED_FOR_SANCTION`/`REJECTED`, deterministic Markdown memo template (no LLM yet), `DECISION_RECORDED` audit event, optional webhook.
- AC: API_SPEC §2.4–2.5 behaviours incl. stale-analysis and comments-required errors; memo contains every finding and key metric with citations.

### P1-13 Evaluation harness v1 (M) — M15
- `uv run python -m eval.run --dataset synth/output/<name>` computes SC-2..SC-7 against ground truth; logs to MLflow (if available) and writes `eval/reports/<timestamp>.md`.
- AC: report produced on the synthetic set; numbers recorded in PROGRESS.md.

### P1-15 Image uploads via LLM vision (M) — M04, M05, M16, M15
- Accept `image/jpeg` and `image/png` files; image validation (Pillow, `uv add pillow`); render image-only PDF pages; vision transcription per M05 §4.1a with the verbatim-only contract (D-032, R-09 exception); transcription cache; findings `FND_DOC_VISION_TRANSCRIBED`, `FND_DOC_VISION_LOW_LEGIBILITY`; M16 generates photo/scan-style images of statement pages; M15 measures vision accuracy.
- Verify the configured provider's vision-capable model id from provider docs before setting `VISION_MODEL` (R-04).
- AC: on M16 image cases, ≥ 95% of bank rows read by vision pass running-balance validation (SC-11); rows that fail are flagged and the document is PARTIAL/FAILED; no metric uses a value that failed validation without a finding; tests use a stubbed vision client.

### P1-14 Retire legacy endpoints + Phase-1 E2E (S) — M01/M12
- Ask the user for approval; then remove legacy `/documents/*` and `/workflows/*` routes, legacy graph and parser (tables stay, D-023). Update CURRENT_STATE.md fully.
- AC: integration tests cover create application → upload (one combined PDF; and separately, labelled files incl. one image) → processing (eager Celery, stub LLM/vision) → review → decision → audit verify.

**Phase 1 exit:** SC-2, SC-3, SC-4, SC-5 (bank personas), SC-6, SC-7, SC-8, SC-9, SC-10 met on the synthetic set.

---

## Phase 2 — GST + ITR cross-checks
**Execution order:** P2-01 → P2-02 → P2-03 → P2-04

### P2-01 GST extractor + generator (M) — M06, M16
- GSTR-3B monthly summaries (taxable turnover, tax, filing date) and GSTR-1 totals; generator produces GST pages consistent with persona revenue, plus a GST_MISMATCH persona and LATE_FILING persona.
- AC: extraction accuracy 100% on generated fields; migration for `gst_filings`.

### P2-02 ITR extractor + generator (M) — M06, M16
- ITR-3/4 key figures and AY; ITR_MISMATCH persona.
- AC: as P2-01 for `itr_filings`.

### P2-03 Cross-document reconciliation (M) — M09, M08, M11
- GST turnover vs operating bank credits (monthly + aggregate), ITR turnover vs GST annual, declared annual turnover vs GST/ITR, GSTIN/PAN consistency, filing regularity.
- AC: finding codes in M09 §5 (Phase 2) tested; profile tolerances used.

### P2-04 Evaluation extension (S) — M15
- AC: SC-5/SC-6 met including GST/ITR personas.

---

## Phase 3 — Financial statements, bureau, KYC, existing loans, AI review
**Execution order:** P3-01 → P3-02 → P3-03 → P3-04 → P3-05 → P3-06 → P3-07

### P3-01 Financial statements extractor (L) — M06
- Key P&L and balance sheet lines, fiscal year, auditor opinion detection, field→page map; long reports supported (chunked processing reusing the map-reduce idea from the legacy graph).
### P3-02 AI review agent (L) — M10
- Qualitative findings (auditor qualifications, related-party notes, contingent liabilities, going-concern language, narrative contradictions) with resolvable citations; neutral language; no numbers.
### P3-03 Bureau report extractor (M) — M06
- Accounts, EMIs, DPD, status, score, enquiries.
### P3-04 KYC & identity consistency (M) — M06, M09
- PAN, GSTIN, Udyam extraction; name/ID consistency across all documents and declared data.
### P3-05 Existing loan statements (S) — M06
### P3-06 Debt and coverage checks (M) — M08, M09
- Three-way EMI check (declared / bank-detected / bureau+loan statements), DSCR from financials, financials vs GST/bank revenue.
### P3-07 Evaluation extension (S) — M15, M16
- New personas: QUALIFIED_AUDIT, UNDISCLOSED_BUREAU_LOAN, IDENTITY_MISMATCH, HIGH_DPD.
- AC (phase): full document pack produces one consolidated review package; SC targets hold on the extended set.

---

## Phase 4 — Memo narrative, UI, pilot readiness
**Execution order:** P4-01 → P4-03 → P4-02 → P4-04 → P4-05 → P4-06 → P4-07

### P4-01 LLM-assisted memo narrative (M) — M13
- LLM writes narrative paragraphs referencing metric/finding keys; code substitutes all numbers; memo passes a "no unexplained numbers" check.
### P4-03 Webhooks hardening (S) — M13
- Signed webhooks with retries and delivery log.
### P4-02 Simple underwriter UI (L) — new module M17 (spec to be written before starting)
- Case queue by tier, review package view with clickable citations (page text), approve/reject with comments.
### P4-04 Vision quality review (M) — M05/M06
- Review vision transcription accuracy and cost on the eval set (and later on pilot data); if accuracy is insufficient, propose alternatives (dedicated OCR such as Textract or Tesseract) to the user before changing anything (R-05). Image support itself ships in P1-15 (D-032).
### P4-05 Security & privacy hardening (L) — M01/M02/M14
- Encryption at rest for PII columns (`page_text`, narrations, identity values), retention/deletion policy (user decision), access logging, tracing content controls (disable raw content in LangSmith/MLflow), DPDP Act review, secrets management, dependency scanning. **Only after this task may real data be used (R-17).**
### P4-06 Deployment hardening (M) — M01
- CI (tests + ruff), container image scanning, production compose/K8s notes, backups for Postgres and S3.
### P4-07 Pilot readiness checklist (S)
- Runbook, monitoring dashboards, support process, model/prompt change procedure.

---

## Evaluation credibility track (EV) — see [EVALUATION_PLAN.md](EVALUATION_PLAN.md)
Approved by the user on 2026-12-07; runs ahead of Phase 2. Acceptance criteria are in the plan.

| Task | Status |
|---|---|
| EV-01 Frozen dataset splits + checksums | DONE (2026-12-07, D-067) |
| EV-02 Cost & latency telemetry | DONE (2026-12-07, D-068) |
| EV-03 Confidence intervals & breakdowns | DONE (2026-12-07, D-069) |
| EV-04 Variant comparison (rules only / Bedrock Nemotron Super + Kimi K2.5 vision) | DONE 2026-12-08 (D-075; GPT comparison optional) |
| EV-05 Error analysis & fix loop (SC-6, SC-8 first) | TODO |
| EV-06 LLM-as-judge for qualitative findings | TODO |
| EV-07 CI regression gate (GitHub Actions) | DONE (core): backend `ci.yml`, `eval/gate.py`, `thresholds.yaml`, `baseline_ci.json`; weekly real-LLM run + PROMPT_VERSION check deferred; first GitHub run unverified |
| EV-08 Real-world sanity set | OPTIONAL — needs R-17 exception decision |
| EV-09 Production feedback signals | LATER — product decision |
| EV-10 Publish results | TODO |
