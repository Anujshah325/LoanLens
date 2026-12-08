# EVALUATION_PLAN.md — Making LoanLens's accuracy numbers credible

> Status: **APPROVED (2026-12-07)**. EV-01, EV-02, EV-03 **DONE** (D-067…D-070); EV-04 next
> (needs API keys). Extends M15 (evaluation harness) and M16 (synthetic data). It does not
> replace them. Task status lives in [ROADMAP.md](ROADMAP.md) ("Evaluation credibility track").

---

## 1. Goal

Be able to publish a statement like this and defend it:

> *On 200 held-out synthetic applications (≈4,800 pages, 2 unseen bank layouts, 30% scanned
> images): page classification 97.3% (95% CI 96.4–98.1), transaction categorisation 98.8%,
> planted-anomaly recall 92%, finding precision 88%, 100% valid citations; ₹2.40 and 38 s (p50)
> per application with model X. A rules-only baseline scores …*

These numbers are an illustration of the format, not results.

**Done means:**
1. Every headline metric comes from a **frozen, never-tuned-on** test set.
2. Every headline metric has a **sample size and a confidence interval**.
3. **Cost (₹) and latency (p50/p95)** are measured per application.
4. A **comparison of variants** shows what the LLM adds over rules alone.
5. A **CI gate** stops a code or prompt change from silently lowering accuracy.

## 2. Where we are (from PROGRESS.md "Evaluation results")

| Gap | Evidence | Why it matters |
|---|---|---|
| Tiny real-LLM samples | 5 cases (`dev_v1`) and 3 cases (`vision_v1`) | "100% on 5 cases" has a 95% CI of about 48–100%, so it is not evidence |
| Test data = tuning data | Same `dev_v1` generator and seeds used while building | High scores may be overfitting to our own synthetic quirks |
| No cost metric | `app/services/llm.py` does not capture token usage | Cannot answer "what does one application cost?" |
| No uncertainty | Reports give point estimates only | Reviewers cannot tell signal from noise |
| No baseline | No rules-only or other-model runs on the same data | Cannot show the LLM's added value |
| Failing targets not yet worked on | SC-6 finding precision 0.375 (target ≥ 0.80); SC-8 0.80 (target 1.00); SC-5 0.83 (target ≥ 0.90) | The evals already found real problems |
| No CI | No `.github/workflows` | Regressions are caught only by hand |

**What already exists and will be reused:**
- `eval/run.py`, `eval/metrics.py`, `eval/report.py` (SC-1…SC-11, confusion matrix, worst-20 cases, MLflow logging).
- `synth/generate.py` (`--seed`, `--count`, `--layouts`, `--images-ratio`) with `ground_truth.json` per case.
- Six bank layouts, L1–L4 for development and **L5–L6 already marked `held_out`**.
- Nine personas with expected finding codes.

## 3. Design principles

1. **Extend the existing harness; don't add a second one.** All new measures go into `eval/metrics.py`.
2. **Exact ground truth where it exists, a judge model only for free text.** Page types, categories, amounts and planted anomalies are known exactly from the generator, so they are scored deterministically.
3. **Split data like a machine-learning project:** `dev` (tune freely), `test` (look only at final numbers), `stress` (robustness).
4. **Clustered statistics.** Pages and transactions within one application are correlated, so confidence intervals are bootstrapped over **cases**, not rows.
5. **Reproducible.** A dataset manifest with checksums, git commit, prompt versions, model id and temperature are recorded in every report.
6. **Synthetic first (R-17).** Any real document is a separate, opt-in, local-only set (§4 EV-08, needs a user decision).

## 4. Workstreams

### EV-01 — Frozen dataset splits
**What**
- Add `--split {dev,test,stress}` to `synth/generate.py`, using **disjoint seed ranges**: dev 1–9,999, test 100,000+, stress 200,000+.
- `test_v1`: 200 cases, all 9 personas balanced (~22 each), and bank statements **only on held-out layouts L5–L6**.
  - `--images-ratio 0.3`.
  - 10% deliberately mislabelled files, for the label-verification metric.
- `dev_v2`: 50 cases on L1–L4. This is the only set used while tuning.
- Write `dataset_manifest.json` per dataset: generator git commit, seed range, counts per persona, layout and doc type, and a SHA-256 of every file plus a combined dataset hash.
- `eval/run.py` refuses to run a `test` split unless the manifest hash matches. It prints that hash into the report.

**Acceptance**
- Regenerating with the same arguments gives the same dataset hash.
- A unit test asserts that the dev and test seed ranges don't overlap and that test uses only `held_out` layouts.

### EV-02 — Cost and latency telemetry
**What**
- A LangChain callback handler (`app/services/llm_usage.py`) records, for every call:
  - purpose (splitter / column_mapper / classifier / vision / review), provider, model, prompt_version;
  - input and output tokens (`usage_metadata`), latency in ms, and whether it was retried.
- Records collect into a per-run `ContextVar` list. Wire the handler in once at `build_llm()` / `get_vision_llm()`, so the four call sites (`bank_statement.py`, `classifier.py`, `llm_fallback.py`, `vision.py`) need no changes.
- `eval/pricing.yaml`: price per 1M input and output tokens for each model, plus the `usd_inr` rate. It's versioned and its date is shown in reports.
- Per case: total tokens, ₹ cost, number of LLM calls, wall-clock time per pipeline stage (from the existing node start/end logs).
- Aggregates: ₹ per application (mean, p50, p95), ₹ per page, latency p50/p95 overall and per stage.
- The same records also go to structured logs as counts and timings only, never document text (CODING_STANDARDS §6).

**Acceptance**
- A stub-mode test with a fake model returning fixed `usage_metadata` produces exact token and ₹ totals (computed with Decimal).

### EV-03 — Confidence intervals and breakdowns
**What**
- `eval/stats.py`:
  - a **case-level bootstrap** (2,000 resamples, fixed seed) for every ratio metric;
  - a Wilson interval for case-level proportions (SC-9, SC-10).
- Reports show `value [lo–hi] (n=…)`.
- Breakdowns per **persona**, **layout**, **source** (text PDF vs image) and **doc type**.
- Per-finding-code precision and recall table (feeds EV-05).
- A pass/fail column against the VISION.md targets uses the **lower bound** of the interval, so we only claim a target is met when the data supports it.

**Acceptance**
- Unit tests against hand-computed intervals on small inputs.
- The report renders the new columns.

### EV-04 — Variant comparison
**What**
- `eval/variants.yaml` defines named variants:
  - `rules_only`: LLM disabled; splitter rules, rule classifier and deterministic column mapping only;
  - `nemotron`, `claude`, `gpt4o`: provider and model overrides;
  - optionally `no_vision`.
- `eval/run.py --variant <name>` (repeatable).
- `eval/compare.py` builds one side-by-side markdown table from several report JSONs. It requires the **same dataset hash**.
- Columns: SC-2, SC-3, SC-4, SC-5, SC-6, SC-7, SC-11, ₹/app, p50 time, failure rate.
- To control cost, run the comparison on a 60-case stratified subset of `test_v1` first, then the full 200 only for the chosen model.

**Acceptance**
- `compare.py` refuses to mix datasets.
- The table appears in the report and in the README.

### EV-05 — Error analysis and fix loop (start with SC-6 finding precision)
**What**
- `eval/report.py` adds an **error taxonomy** section. Each false-positive or false-negative finding is tagged with a cause:
  - `upstream_extraction` (wrong numbers in, wrong finding out);
  - `classification` (wrong transaction category);
  - `rule_threshold` (rule fires on legitimate data);
  - `expected_incidental_missing` (ground truth should list it);
  - `phase2_not_implemented` (GST/ITR findings: excluded and reported separately, not hidden).
- Process:
  1. Run on `dev_v2`.
  2. Read the per-code table and the worst cases.
  3. Fix the rule, prompt or ground truth.
  4. Bump the prompt or policy version.
  5. Re-run `dev_v2`.
  6. Only at the end, run `test_v1` once.
- Record each round in `eval/reports/ERROR_ANALYSIS.md`: before, cause, fix, after.
- Also close the SC-8 gap: list every memo number that is not traceable to code, and fix its source.

**Acceptance**
- SC-6 ≥ 0.80 and SC-8 = 1.00 on `dev_v2`, then confirmed on `test_v1`.
- The write-up exists.

### EV-06 — LLM-as-judge for qualitative AI findings
**What**
- Only for free-text `source=AI` findings, where exact matching is impossible.
- `eval/judge.py` uses a **different model family from the one generating findings**, temperature 0, and a versioned rubric prompt (`judge:v1.0.0`).
- Each finding is scored on:
  1. **grounded**: the quote exists on the cited page (checked deterministically first);
  2. **supported**: the claim follows from the quote;
  3. **neutral wording** (R-12 / FR-12);
  4. **useful**: not a restatement of a rule finding.
- **Calibration:** a human (you) labels 30–40 findings with the same rubric, via a small CSV. Report judge–human agreement (Cohen's κ). The judge's scores are reported only if κ ≥ 0.6.

**Acceptance**
- Judge scores appear in the report together with κ.
- The calibration CSV is kept under `eval/calibration/`, synthetic only.

### EV-07 — CI regression gate
**What**
- `.github/workflows/eval.yml`:
  - **On every PR:** ruff, pytest, then the stub-mode eval on a fixed 12-case `ci_v1` dataset, generated in CI from a fixed seed (fast, no API keys).
  - **Weekly or manual dispatch:** real-LLM eval on the 60-case `test_v1` subset. Uses a repository secret, synthetic data only, and uploads the report as an artifact.
- `eval/thresholds.yaml` sets hard floors (e.g. SC-7 = 1.0, SC-9 = 1.0, SC-10 = 1.0) and allowed drops against a committed baseline JSON (e.g. SC-2 may not drop more than 1 percentage point).
- The `eval/run.py --check-thresholds` exit code fails the job.
- Enforce the M15 §3.5 rule automatically: if a `PROMPT_VERSION` constant changes in a PR, the PR description must link a real-LLM report. A small script checks this.

**Acceptance**
- A deliberately broken classifier rule makes the PR job fail. Verify with a throwaway branch.

### EV-08 — Real-world sanity set (optional, needs a user decision)
**What**
- 10–20 real bank statements with the owner's consent, with names, account numbers and identifiers redacted **before** they reach the machine.
- Hand-label only a few facts per document: monthly total credits, EMI debits, bounce count, opening and closing balance.
- Stored outside the repo (path from an `EVAL_REAL_DIR` environment variable), excluded by `.gitignore`.
- Never sent to LangSmith.
- Run only with a provider whose terms you accept.
- Report only aggregate numbers, e.g. "balance check passed on 14/15 real statements".

**Why it is optional:** RULES/R-17 says synthetic data only. Using real documents needs an explicit exception recorded in PROGRESS.md "Exceptions to rules".

### EV-09 — Production feedback signals (later, design only now)
**What**
- Treat underwriter actions as labels: a finding marked not relevant, a decision that disagrees with the tier, a dismissed citation.
- Needs a small API and UI addition ("mark finding as not useful"). This **changes the underwriting workflow, so it is a user decision**.
- Track *finding usefulness rate* and *tier agreement* weekly.
- Turn reviewed hard cases (anonymised) into new synthetic personas.

**Acceptance (now):** a design note only; nothing built until approved.

### EV-10 — Publishing results
**What**
- `eval/reports/LATEST.md` (generated), a README "Results" section (headline table + variant comparison + cost), and the PROGRESS.md "Evaluation results" row.
- MLflow run per eval, tagged with the dataset hash and variant.
- A short methodology paragraph: how data is generated, what "held out" means, known limits (synthetic-to-real gap).

## 5. Order and effort

| Step | Tasks | Effort (approx.) | Output you can show |
|---|---|---|---|
| 1 | EV-01, EV-02, EV-03 | 2–3 days | Credible numbers with intervals, cost and latency on 200 cases (stub plus one real model) |
| 2 | EV-04 | 1 day + API time | "What the LLM adds" comparison table |
| 3 | EV-05 | 2–4 days (depends on findings) | SC-6 / SC-8 fixed; error-analysis write-up |
| 4 | EV-07 | 1 day | CI badge; regressions blocked |
| 5 | EV-06 | 1–2 days + 1 hour of your labelling | Quality scores for AI-written findings |
| 6 | EV-10 | 0.5 day | README results |
| later | EV-08, EV-09 | — | Real-world check; production feedback |

**Real-LLM cost:** measure tokens on 5 cases first (EV-02), then multiply. Don't guess before then. Throttle with `--sleep-seconds` for rate limits.

## 6. Why this approach (and not the alternatives)

| Alternative | Why not (as the main approach) |
|---|---|
| **Just run the existing harness on more real-LLM cases** | Bigger *n* helps, but it's still the data we tuned on, with no intervals, cost or baseline. The numbers would look bigger without becoming more trustworthy. We still do this, inside EV-01/03. |
| **Public datasets** | No public, labelled dataset of Indian MSME bank statements, GST and ITR packs with planted anomalies exists. Generic OCR or invoice sets don't test our task (running-balance checks, EMI detection, declared-vs-verified figures). |
| **Hand-label lots of real documents** | Privacy (borrower data), R-17 (synthetic only), and hours of labelling per pack. Planted anomalies can't be known in real data, so recall can't be measured. Used only as a small sanity check (EV-08). |
| **A generic eval framework (Ragas, DeepEval, promptfoo) as the core** | These target RAG and chat answers (faithfulness, answer relevance). Our outputs are structured: page types, amounts, categories, finding codes, with **exact** ground truth. Exact scoring is cheaper, deterministic and more convincing than model-graded scoring. Our harness already computes SC-1…SC-11. We reuse the *idea* of an LLM judge only for free text (EV-06), and MLflow/LangSmith for tracking. |
| **LLM-as-judge for everything** | Unnecessary where exact truth exists. It adds cost, noise and judge bias. A judge is also only trustworthy once calibrated against humans (hence κ in EV-06). |
| **Only end-to-end accuracy (e.g. "tier correct")** | One number hides *where* it fails. Component metrics (pages, then rows, then categories, then findings) show the step to fix. That's why the harness scores every stage and EV-05 tags root causes. |
| **Point estimates without intervals** | With 5–50 cases a 3-point difference is noise. Case-level bootstrap intervals are the cheapest way to make claims honest. |

**In short:** the synthetic generator knows the exact truth for every page, transaction and planted anomaly. That's rare and valuable. The plan builds on it:
- add the missing scientific discipline (held-out split, intervals, baselines);
- add the missing business metric (₹ and seconds);
- automate it (CI) so the numbers stay true as the code changes.

## 7. Risks

| Risk | Mitigation |
|---|---|
| Synthetic-to-real gap (real statements are messier) | Held-out layouts + stress set (rotation, low DPI, noise, long packs); optional EV-08; state the limit in the README |
| Real-LLM runs cost money or hit rate limits | Measure on 5 cases first; 60-case subset for comparisons; `--sleep-seconds`; cache vision transcriptions by (checksum, page) as already done in D-062 |
| Non-deterministic LLM outputs | Temperature 0; repeat the 60-case run 3× once and report run-to-run spread |
| Leakage (tuning on test) | Disjoint seeds + manifest hash check; test numbers produced only at the end of a fix cycle |
| Judge model bias | Different model family from the generator; κ calibration; judge used only for free text |

## 8. Decisions needed from the user

1. **Approve the plan and its order** (recommended start: EV-01 → EV-02 → EV-03).
2. **Which real models to compare**, and a rough API budget for real-LLM runs.
3. **CI:** OK to add a GitHub Actions workflow and an API-key repository secret for the weekly real run?
4. **EV-08 real sanity set:** allow an exception to R-17 (local-only, redacted, consented), or stay purely synthetic?
5. **EV-09 feedback button:** later product change, yes or no.

## 9. Implementation notes (EV-01…EV-03, 2026-12-07)

**Built as planned:** splits and checksums (`synth/splits.py`, `synth/ground_truth.py`,
`eval/dataset_integrity.py`), usage telemetry and ₹ cost (`app/services/llm_usage.py`,
`eval/cost.py`, `eval/pricing.yaml`), intervals and breakdowns (`eval/stats.py`,
`eval/metrics.py`, `eval/report.py`). Tests: `tests/unit/test_eval_credibility.py`.

**Changes from the plan text, and why:**
- **Purpose tagging (EV-02):** model clients are cached per provider/model and shared by the
  splitter, column mapper and classifier. So each of the four call sites passes
  `config=llm_call_config("<purpose>")`, a one-line change; the plan said none would be needed.
- **Latency by stage (EV-02):** reported as LLM time per purpose plus total time per case,
  rather than per pipeline node, which needs no log parsing.
- **100% targets (EV-03):** SC-7/8/9 are invariants judged on the observed value. A lower bound
  can never reach 1.0, so a lower-bound rule would report "FAIL" even for 200 perfect cases.
- **Refused packs:** scored as cases that never reached an underwriter instead of aborting
  the run (D-070).
- **Found and fixed while verifying:** `--schema` eval runs crashed on `%` in the Alembic URL,
  and against an already-migrated database they wrote eval rows into `public` (D-070).
- **Vision threads:** the thread pool now copies the caller's context into worker threads.
  Without that, parallel vision calls would not be counted.

**Datasets** (`synth/output/` is git-ignored: regenerate with these commands and compare
`dataset_sha256` in `dataset.json`; `eval.run` checks it automatically):

| Name | Command | Cases | Fingerprint (`dataset_sha256`) |
|---|---|---|---|
| `dev_v2` | `python -m synth.generate --split dev --seed 20261 --count 50 --name dev_v2` | 50 (L1–L4, text PDFs) | `b398e268a2559044252ce9294a6c753dd336202685a91445a1e4d87883c31294` |
| `test_v1` | `python -m synth.generate --split test --seed 100001 --count 200 --name test_v1` | 200 (L5–L6, 30% scanned) | `594ab355928be48342319b5335e03ad195bc83758fb7c5f96c12e7b9a0f119bb` |
| `stress_v1` | `python -m synth.generate --split stress --seed 200001 --count 50 --name stress_v1` | 50 (all scanned, harsh, 24 months) | `f628c5137d5d648b77f4efb6eb5deaca1cd7631bce5b88c6ea138bf362b28448` |
| `ci_v1` | `python -m synth.generate --split ci --seed 300001 --count 12 --name ci_v1` | 12 | `9fffa2628dbf91edca8cd0e62c45e5f0adff840cab2091e40cc93cc553cc65d6` |

**First held-out baseline (rules only, no LLM), `test_v1`, 200 cases:**
[report](../eval/reports/20261207T030441Z_test_v1.md).
- Page types: 0.9471 [0.9387–0.9552] on text pages.
- Balance check: 1.0000 [0.9715–1.0000] on 20,294 held-out rows.
- Anomaly recall: 0.5979 [0.5181–0.6862].
- Finding precision: 0.1565 [0.1279–0.1876].
- Citations, memo numbers and human gate: 1.0000.

Without an LLM, transactions stay unclassified and scanned pages unread. The biggest sources
of false findings are `FND_DOC_MISSING_REQUIRED` (GST/ITR not in Phase-1 packs, 418) and
`FND_POL_INCOME_NOT_COMPUTABLE` (183), which is the starting point for EV-05.

**How to run:**
```bash
uv run python -m eval.run --dataset synth/output/dev_v2 --llm stub               # free, rules only
uv run python -m eval.run --dataset synth/output/dev_v2 --llm real --limit 5     # measure tokens/₹ first
uv run python -m eval.run --dataset synth/output/test_v1 --llm real --tag "<model>"  # headline run
```

## 10. CI gate (EV-07 core, 2026-12-07)
- Backend: `.github/workflows/ci.yml` (jobs `backend`, `eval-gate`). Frontend: `.github/workflows/ci.yml` in the frontend repo.
- Gate: `python -m eval.gate <report.json>`; rules in `eval/thresholds.yaml`; baseline `eval/baseline_ci.json` (rewrite deliberately with `--write-baseline` after an intended change).
- **Unverified until the first GitHub run:** the generated `ci_v1` fingerprint on Linux must equal `9fffa262…`; if image rendering differs across platforms the gate fails on purpose and the baseline must be regenerated on CI.
- Deferred: weekly real-LLM run (needs secret), PROMPT_VERSION-change check, CD.

## 11. EV-04 results (2026-12-08)
First 60 cases of `test_v1` (held-out layouts L5–L6, fingerprint `594ab355…`, integrity verified), same code, two variants. 95% intervals are case-level bootstrap (D-069).

| Metric | Target | Rules only | Bedrock (Nemotron Super 120B text + Kimi K2.5 vision) |
|---|---|---|---|
| SC-2 Page classification (text pages) | ≥ 97% | 94.8% [93.1, 96.3] | **100%** [92.0, 100] (461 pages) |
| Scanned pages classified | — | 0% (167 pages unread) | **100%** |
| SC-3 Balance pass rate (all rows) | ≥ 98% | 100% (6,025 rows, text only) | **99.6%** [99.0, 99.9] (8,184 rows) ✔ at 95% |
| SC-4 Transaction classification | ≥ 95% | 2.2% | **99.5%** [99.1, 99.9] ✔ at 95% |
| SC-5 Planted anomaly recall | ≥ 90% | 65.4% [50.9, 81.0] | **90.4%** [83.0, 97.8] |
| SC-6 Finding precision (all) | ≥ 80% | 16.5% | 44.7% [36.9, 52.6] |
| — excluding Phase-2 missing-doc findings | — | 23.1% | **93.9%** |
| SC-11 Vision transcription balance pass | ≥ 95% | N/A | **98.3%** [96.6, 99.5] ✔ at 95% (2,159 rows) |
| EMI detection match | — | 72.2% | **100%** |
| Verified revenue within 0.5% | — | 0% | **90.7%** |
| SC-7/8/9 citations, memo numbers, human gate | 100% | 100% | 100% |
| SC-1 p95 time to review | < 600 s | 1.3 s | 151 s |
| ₹ per application (mean / p50 / p95) | — | 0 | **1.84 / 0.57 / 6.91** (₹110 for 60 cases) |
| LLM calls (failed) | — | 0 | 402 (0) |

Reading it: the AI variant meets SC-3, SC-4 and SC-11 with 95% confidence and reaches the SC-5 target on the point estimate. Finding precision is held down almost entirely by `FND_DOC_MISSING_REQUIRED` (108 of 114 false positives): Phase-1 packs carry no GST/ITR documents, so the policy reports them missing. That is the EV-05 starting point (and Phase 2). Prices: Bedrock catalog 2026-12-08, USD→INR 85 (assumption). Reports: `eval/reports/20261208T104605Z_test_v1.*` (rules) and `20261208T113751Z_test_v1.*` (Bedrock).
