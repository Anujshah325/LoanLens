# PROGRESS.md — Live Project Status and Handoff Log

> **Update this file at the end of every session (R-26).** Write for a stranger (R-27). Newest entries at the top of each section.

---

## Snapshot
| Item | Value |
|---|---|
| Current phase | **Phase 1 — Core Value** (in progress) |
| **NEXT task** | **P1-04** Applications API ([ROADMAP.md](ROADMAP.md#p1-04-applications-api-m--m03)) |
| Then | P1-05 → P1-06 → P1-07 → P1-08 → P1-09 → P1-10 → P1-11 → P1-12 → P1-13 → P1-15 → P1-14 |
| Verified baseline | `uv run pytest` → **308 passed, 2 skipped, 1 warning** (2026-12-01, after P1-03). The 2 skips are the real-Postgres tests (`tests/integration/test_audit_postgres.py`, `test_policy_sync_postgres.py`), which run only when `TEST_DATABASE_URL` is set. It **passes** against a Postgres 15 container (see below). |
| Last updated | 2026-12-01 — P1-03 completed (Claude) |

## In progress / handoff notes
_Nothing half-done._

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
| Q-1 | Confirm D-014: a new submission (e.g. adding a missing document via carry-forward) while `IN_REVIEW` replaces the current analysis; decided applications are immutable. (User answered with the upload-mode design, D-031; this rule itself is not yet explicitly confirmed.) | P1-05 | Accept |
| Q-2 | Confirm D-024: roles ADMIN / UNDERWRITER / INTAKE; the creator of an application cannot decide it. | P0-03 | Accepted ("Proceed" 2026-12-01) |
| Q-3 | Confirm D-012 reading: every application (even tier 1) goes to a human. | P0-05 | Accepted ("Proceed" / next steps 2026-12-01; mandatory human_gate enforced in P0-05) |
| Q-4 | Commit the existing uncommitted work before Phase 0 starts? | P0-01 | Resolved — user chose to proceed directly on existing working tree (2026-12-01) |
| Q-6 | Confirm D-030 conservative revenue rules (unclassified and cash credits not counted as revenue by default; FOIR uses the highest EMI figure). | P1-09 | Accept |

## Done
| Date | Task | Summary |
|---|---|---|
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
| 2026-12-01 | `reportlab` | dev | P1-02 synthetic PDF generation (`synth/`) + resolves `BUG-16` |
| 2026-12-01 | `pyyaml` | runtime | P1-03 policy profiles are YAML. It was already installed transitively; now declared explicitly because `app/` imports it (R-22) |
| 2026-12-01 | `ruff` | dev | P0-08 linter/formatter (`E,F,I,B,UP`, line-length 100) |
| 2026-12-01 | `alembic` | runtime | P0-07 schema migrations replacing `init_db()` inline DO-blocks |

## Evaluation results
_None yet._ (Record SC-1…SC-10 numbers from M15 reports here with date, dataset, prompt versions.)

## Exceptions to rules
_None._ (If the user tells you to deviate from a rule, record it here with date and scope.)
