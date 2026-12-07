# LoanLens — Documentation Index (START HERE)

> **To any AI agent or developer picking up this project:** this `docs/` folder is the single source of truth for what LoanLens is, how it is built, and what to do next. Read the files below **in order** before writing any code. If the code and these docs disagree, stop and report it to the user (see [RULES.md](RULES.md), rule R-03).

---

## What LoanLens is (one paragraph)
LoanLens is a backend platform for **lenders** that make loans to small businesses (MSMEs) in India. A borrower submits their documents (bank statements, GST returns, ITR, financial statements, credit bureau report, KYC, existing loan statements) either as **one combined PDF** or **one labelled file per document** (PDF or image). LoanLens reads every page (AI vision only to transcribe images), splits and verifies the documents, extracts the data, **uses AI only to read and classify**, **uses deterministic code to calculate every number**, reconciles what the borrower *declared* against what the documents *prove*, applies the lender's configurable credit policy to assign a risk tier, and hands a complete review package to a **human underwriter**, who either **APPROVES** (the case is referred onward for sanction) or **REJECTS** it. Every step is recorded in a tamper-evident audit ledger.

---

## Reading order

| # | File | What it gives you | Must read? |
|---|---|---|---|
| 1 | [RULES.md](RULES.md) | Mandatory rules for every agent: process, safety, git, handoff | **Yes, always** |
| 2 | [PROGRESS.md](PROGRESS.md) | Where the project is right now and the exact next task | **Yes, always** |
| 3 | [VISION.md](VISION.md) | Goal, users, problem, principles, success metrics, non-goals | Yes (first session) |
| 3a | [END_TO_END_FLOW.md](END_TO_END_FLOW.md) | Plain-language walkthrough of one application from upload to decision; which databases/services are needed | Yes (first session) |
| 4 | [ARCHITECTURE.md](ARCHITECTURE.md) | System design, layers, pipeline, module map, tech stack, security | Yes (first session) |
| 5 | [CODING_STANDARDS.md](CODING_STANDARDS.md) | How code must be written: naming, structure, typing, tests, LLM usage | Yes, before coding |
| 6 | [CURRENT_STATE.md](CURRENT_STATE.md) | What the code does **today**, file by file, plus the known-bug list | Yes, before coding |
| 7 | [ROADMAP.md](ROADMAP.md) | Phases and numbered tasks, with acceptance criteria | Yes, before coding |
| 7a | [EVALUATION_PLAN.md](EVALUATION_PLAN.md) | Proposed plan (`EV-01`–`EV-10`) to make accuracy, cost and latency numbers credible | When working on evaluation |
| 8 | [DATA_MODEL.md](DATA_MODEL.md) | Every target table, column, enum and state machine | When touching data |
| 9 | [API_SPEC.md](API_SPEC.md) | Every target endpoint, request, response and error | When touching the API |
| 10 | [modules/](modules/) | One detailed spec per module (M01–M16) | The module(s) your task touches |
| 11 | [DECISIONS.md](DECISIONS.md) | Every product/technical decision and why | When unsure "why" |
| 12 | [GLOSSARY.md](GLOSSARY.md) | Finance and project terms (FOIR, DSCR, GSTR-3B, EMI, tier…) | When a term is unclear |

---

## Module index

| ID | Module | Spec | Phase |
|---|---|---|---|
| M01 | Platform Core (config, logging, errors, startup) | [modules/M01_platform_core.md](modules/M01_platform_core.md) | 0 |
| M02 | Identity & Access (reviewers, API keys, roles) | [modules/M02_identity_access.md](modules/M02_identity_access.md) | 0 |
| M03 | Loan Applications (declared figures, lifecycle) | [modules/M03_loan_applications.md](modules/M03_loan_applications.md) | 1 |
| M04 | Submission Intake & Storage (combined PDF or per-document files/images, versions) | [modules/M04_submission_intake.md](modules/M04_submission_intake.md) | 1 |
| M05 | Document Splitter & Page Reader (vision, classification, label verification, manifest) | [modules/M05_document_splitter.md](modules/M05_document_splitter.md) | 1 |
| M06 | Extractors (bank, GST, ITR, financials, bureau, KYC, loans) | [modules/M06_extractors.md](modules/M06_extractors.md) | 1–3 |
| M07 | Transaction Classifier (LLM) | [modules/M07_transaction_classifier.md](modules/M07_transaction_classifier.md) | 1 |
| M08 | Financial Engine (metrics) | [modules/M08_financial_engine.md](modules/M08_financial_engine.md) | 1 |
| M09 | Reconciliation Engine (findings) | [modules/M09_reconciliation_engine.md](modules/M09_reconciliation_engine.md) | 1–3 |
| M10 | AI Review Agent (qualitative red flags) | [modules/M10_ai_review_agent.md](modules/M10_ai_review_agent.md) | 3 |
| M11 | Policy Engine (profiles, risk tier) | [modules/M11_policy_engine.md](modules/M11_policy_engine.md) | 1 |
| M12 | Workflow Orchestration (LangGraph, human gate) | [modules/M12_workflow_orchestration.md](modules/M12_workflow_orchestration.md) | 0–1 |
| M13 | Decisions & Credit Memo | [modules/M13_decisions_credit_memo.md](modules/M13_decisions_credit_memo.md) | 1, 4 |
| M14 | Audit Ledger | [modules/M14_audit_ledger.md](modules/M14_audit_ledger.md) | 0 |
| M15 | Observability & Evaluation | [modules/M15_observability_evaluation.md](modules/M15_observability_evaluation.md) | 1 |
| M16 | Synthetic Data Generator | [modules/M16_synthetic_data.md](modules/M16_synthetic_data.md) | 1 |

---

## Kickoff prompt (for the project owner to paste into any coding agent)
```
You are joining the LoanLens project. The folder docs/ is the single source of truth.
1. Read docs/README.md, then docs/RULES.md and docs/PROGRESS.md, then (first time) docs/VISION.md,
   docs/END_TO_END_FLOW.md, docs/ARCHITECTURE.md, docs/CODING_STANDARDS.md and docs/CURRENT_STATE.md.
2. Follow docs/RULES.md strictly. In particular: never commit or push; AI must never calculate
   numbers; ask me before any product decision or destructive action.
3. Run `uv run pytest` and confirm the baseline matches docs/PROGRESS.md.
4. Take the task marked NEXT in docs/PROGRESS.md. Read its entry in docs/ROADMAP.md and the module
   specs it names in docs/modules/. Tell me your plan in a few lines, then implement it.
5. Before you stop, update docs/PROGRESS.md (and other docs if something changed) so the next
   agent can continue.
```

## How to start a session (summary of the handoff protocol)
1. Read [RULES.md](RULES.md) and [PROGRESS.md](PROGRESS.md).
2. Find the task marked **NEXT** in PROGRESS.md. Read its entry in [ROADMAP.md](ROADMAP.md) and the module spec(s) it names.
3. Run the test suite (`uv run pytest`) and confirm the baseline before changing anything.
4. Do the task. Follow [CODING_STANDARDS.md](CODING_STANDARDS.md).
5. Before you stop, update PROGRESS.md (and DECISIONS.md / module specs if anything changed). **Do not commit** — the user commits (rule R-20).

## Document conventions
- **"Current"** = what the code does today. **"Target"** = what we are building. Every spec says which is which.
- Status tags used in specs: `NOT STARTED`, `IN PROGRESS`, `DONE`, `PARTIAL (legacy exists)`.
- IDs are stable and referenced across files: rules `R-xx`, decisions `D-xxx`, tasks `P<phase>-<nn>`, bugs `BUG-xx`, finding codes `FND_*`, modules `Mxx`.
- "MUST / MUST NOT / SHOULD / MAY" are used in the RFC 2119 sense.
