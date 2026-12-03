# M09 — Reconciliation Engine (Findings)

| Status | Phase | Code |
|---|---|---|
| Phase-1 codes DONE (P1-10); GST/ITR, financials/bureau/KYC NOT STARTED | Bank/completeness/identity-basic: 1 (P1-10) · GST/ITR: 2 · Financials/bureau/KYC: 3 | `app/engine/reconciliation.py` (pure), `app/engine/finding_templates.py`, catalogue in `app/engine/catalogue.py`; `app/services/reconciliation_service.py` (DB input + persistence) |

## 1. Purpose
Compare **declared vs proven** and **document vs document**, and turn every gap, inconsistency, extraction problem and policy breach into a **finding** with evidence. Findings are what the underwriter reads and what the policy engine tiers.

## 2. Rules for this module
- Pure: inputs = declared figures, metrics (M08), extraction results/issues (M06), manifest (M05), identities, policy profile (M11). Output = `list[Finding]`. No DB/LLM.
- Every finding has: catalogue `code`, `category`, default `severity` (profile may override), neutral `title` and `description` (R-15) generated from templates with values inserted by code, `values` as strings, and ≥1 citation (R-10) — except `SYSTEM` findings about missing data, which cite the manifest/document when possible.
- Tolerances and thresholds come from the profile (`tolerances`, `limits`) — no hard-coded credit thresholds (R-13). Defaults below are the shipped **example** profile values.
- Difference % = `(observed − declared) / declared × 100` (declared > 0), shown with sign; when declared = 0 and observed > 0, `difference_pct = null` and description says "declared as zero".

## 3. Interface
```python
def reconcile(inp: ReconciliationInput, profile: PolicyProfile) -> list[Finding]
class Finding(BaseModel):
    code: str; category: FindingCategory; severity: Severity; source: FindingSource
    title: str; description: str; citations: list[Citation]; values: dict[str, str]
    policy_rule_id: str | None = None; confidence: Decimal | None = None
```

## 4. Citation strategy
| Finding about | Cite |
|---|---|
| Revenue / credits | The bank documents' first pages + up to 10 largest relevant transactions (transaction_id, page_number) |
| Non-operating credits | Each contributing transaction above `params.citation_min_amount` (top 20 by amount) |
| EMI | The transactions of the detected series (or "declared" field + statement pages if undetected) |
| Bounces / round trips | Each transaction involved |
| GST/ITR | The filing rows' page numbers and fields |
| Missing document | `field: "manifest"`, no page; description names the missing type |
| Extraction problems | The pages listed in the issue |

## 5. Finding catalogue (authoritative codes)

### 5.1 Declared vs proven (category `DECLARED_VS_PROVEN`)
| Code | Condition (example defaults) | Default severity | Phase |
|---|---|---|---|
| `FND_REC_DECLARED_REVENUE_MISMATCH` | `verified_monthly_revenue` < declared by more than `tolerances.declared_revenue_pct` (15%) | HIGH (CRITICAL if > `tolerances.declared_revenue_critical_pct` 40%) | 1 |
| `FND_REC_DECLARED_REVENUE_UNDERSTATED` | verified exceeds declared by > 50% (unusual; informational) | LOW | 1 |
| `FND_REC_UNDISCLOSED_EMI` | `detected_emi_total` (or bureau, Phase 3) > declared EMI by > `tolerances.emi_abs` (₹2,000) and > `tolerances.emi_pct` (10%) | HIGH | 1 |
| `FND_REC_DECLARED_TURNOVER_MISMATCH` | declared annual turnover vs GST annual outside ±`tolerances.declared_turnover_pct` (20%) | MEDIUM | 2 |

### 5.2 Banking behaviour (category `BANKING_BEHAVIOUR`)
| Code | Condition | Default severity | Phase |
|---|---|---|---|
| `FND_BANK_HIGH_NON_OPERATING_CREDITS` | `non_operating_credit_ratio` > `limits.non_operating_credit_ratio_max` (0.25) | HIGH | 1 |
| `FND_BANK_OWNER_CAPITAL_AS_INFLOW` | any `OWNER_CAPITAL` credits ≥ ₹1,00,000 in window (informational context for revenue) | MEDIUM | 1 |
| `FND_BANK_LOAN_DISBURSAL_INFLOW` | any `LOAN_DISBURSAL` credit in window | MEDIUM | 1 |
| `FND_BANK_HIGH_CASH_DEPOSITS` | `cash_deposit_ratio` > `limits.cash_deposit_ratio_max` (0.30) | MEDIUM | 1 |
| `FND_BANK_BOUNCES` | `bounce_count` ≥ `limits.bounce_count_medium` (1) → MEDIUM; ≥ `limits.bounce_count_high` (3) → HIGH | MEDIUM/HIGH | 1 |
| `FND_BANK_ROUND_TRIPPING` | `round_trip_count` ≥ 1 | HIGH | 1 |
| `FND_BANK_NEGATIVE_BALANCE_DAYS` | `negative_balance_days` > `limits.negative_balance_days_max` (5) | MEDIUM | 1 |
| `FND_BANK_LOW_AVERAGE_BALANCE` | `average_balance_to_emi_ratio` < `limits.abb_to_emi_min` (1.5) | MEDIUM | 1 |
| `FND_BANK_REVENUE_VOLATILITY` | `revenue_volatility_ratio` > `limits.revenue_volatility_max` (0.5) | LOW | 1 |
| `FND_BANK_CUSTOMER_CONCENTRATION` | `top_customer_concentration_ratio` > `limits.customer_concentration_max` (0.5) | LOW | 1 |
| `FND_BANK_INSUFFICIENT_HISTORY` | `window_months` < `metrics.min_months_required` (6) | HIGH | 1 |
| `FND_BANK_PERIOD_GAP` | extractor issue `PERIOD_GAP` | MEDIUM | 1 |

### 5.3 Policy limits (category `POLICY_LIMIT`)
| Code | Condition | Default severity | Phase |
|---|---|---|---|
| `FND_POL_FOIR_EXCEEDED` | `foir_ratio` > `limits.foir_max` (0.50); CRITICAL if > `limits.foir_critical` (0.70) | HIGH/CRITICAL | 1 |
| `FND_POL_INCOME_NOT_COMPUTABLE` | `foir_ratio` is None (zero/unknown income) | CRITICAL | 1 |
| `FND_POL_DSCR_BELOW_MIN` | `dscr` < `limits.dscr_min` (1.25); CRITICAL if < 1.0 | HIGH/CRITICAL | 3 |
| `FND_POL_BUREAU_DPD` | `bureau_max_dpd_12m` ≥ `limits.dpd_high` (30) → HIGH; ≥ `limits.dpd_critical` (90) → CRITICAL | HIGH/CRITICAL | 3 |
| `FND_POL_BUREAU_ENQUIRIES` | `bureau_enquiries_6m` > `limits.enquiries_6m_max` (6) | MEDIUM | 3 |

### 5.4 Cross-document (category `CROSS_DOCUMENT`)
| Code | Condition | Default severity | Phase |
|---|---|---|---|
| `FND_XDOC_GST_VS_BANK` | `gst_to_bank_ratio` outside [`tolerances.gst_bank_ratio_min` 0.7, `tolerances.gst_bank_ratio_max` 1.3] | HIGH | 2 |
| `FND_XDOC_ITR_VS_GST` | `itr_to_gst_annual_ratio` outside ±`tolerances.itr_gst_pct` (15%) | HIGH | 2 |
| `FND_XDOC_GST_FILING_GAPS` | `gst_filing_gap_count` > 0 | MEDIUM | 2 |
| `FND_XDOC_GST_LATE_FILING` | `gst_late_filing_count` ≥ `limits.gst_late_filings_max` (3) | LOW | 2 |
| `FND_XDOC_FINANCIALS_VS_GST` | `financials_to_gst_revenue_ratio` outside ±`tolerances.financials_gst_pct` (15%) | HIGH | 3 |
| `FND_XDOC_BUREAU_LOAN_NOT_DECLARED` | ACTIVE bureau account or existing loan statement not matched to a declared EMI or detected series | HIGH | 3 |

### 5.5 Identity (category `IDENTITY`)
| Code | Condition | Default severity | Phase |
|---|---|---|---|
| `FND_ID_PAN_MISMATCH` | PAN found in any document (ITR, KYC, GSTIN chars 3–12) ≠ declared PAN | CRITICAL | 1 (if present) / 3 |
| `FND_ID_GSTIN_MISMATCH` | GSTIN in documents ≠ declared GSTIN | CRITICAL | 2 |
| `FND_ID_NAME_MISMATCH` | account holder / legal name similarity to business or applicant name < 0.8 (difflib ratio after normalising "M/S", "PVT LTD", punctuation) | HIGH | 1 |
| `FND_ID_MULTIPLE_PANS` | more than one distinct PAN across documents | CRITICAL | 3 |

### 5.6 Completeness and document quality (category `COMPLETENESS`)
| Code | Condition | Default severity | Phase |
|---|---|---|---|
| `FND_DOC_MISSING_REQUIRED` | manifest `missing_required_documents` non-empty (one finding per missing type) (D-007) | HIGH (profile `required_documents[].severity_if_missing`) | 1 |
| `FND_DOC_UNKNOWN_PAGES` | unknown pages > 0 | LOW (MEDIUM if > 10% of pages) | 1 |
| `FND_DOC_IMAGE_ONLY_PAGES` | pages that could not be read at all (vision disabled/failed) > 0 — not analysed | MEDIUM | 1 |
| `FND_DOC_VISION_TRANSCRIBED` | a document was read (fully or partly) by AI vision from images/scans — values extracted, not computed, but less certain (D-032) | LOW | 1 (P1-15) |
| `FND_DOC_VISION_LOW_LEGIBILITY` | vision page legibility < `VISION_MIN_CONFIDENCE` or `[illegible]` cells present | MEDIUM | 1 (P1-15) |
| `FND_DOC_TYPE_MISMATCH` | labelled file's content is a different document type, or contains an extra document (M05 §4.4a) | HIGH (whole file) / MEDIUM (extra part) | 1 |
| `FND_DOC_DUPLICATE_FILE` | same file uploaded more than once in a submission | LOW | 1 |
| `FND_DOC_FILE_INVALID` | a file failed validation and was skipped (code in `values.failure_code`) | MEDIUM | 1 |
| `FND_DOC_EXTRACTION_PARTIAL` | a document's extraction_status = PARTIAL | MEDIUM | 1 |
| `FND_DOC_EXTRACTION_FAILED` | extraction_status = FAILED | HIGH | 1 |
| `FND_DOC_BALANCE_CHECK_FAILURES` | `balance_check_ok_ratio` < `extraction.balance_ok_min` (0.98) | MEDIUM | 1 |
| `FND_DOC_HIGH_UNCLASSIFIED` | `unclassified_credit_ratio` > `limits.unclassified_ratio_max` (0.10) | MEDIUM | 1 |

### 5.7 System (category `SYSTEM`, source `SYSTEM`) — produced by M12 nodes, listed here for completeness
`FND_SYS_CLASSIFIER_DEGRADED`, `FND_SYS_METRICS_FAILED`, `FND_SYS_RECONCILIATION_FAILED`, `FND_SYS_AI_REVIEW_FAILED`, `FND_SYS_POLICY_UNAVAILABLE`. Default severity HIGH; each forces tier floor 3 (M11 §5).

### 5.8 Qualitative (category `QUALITATIVE`, source `AI`) — produced by M10
`FND_AI_AUDITOR_QUALIFICATION`, `FND_AI_RELATED_PARTY`, `FND_AI_CONTINGENT_LIABILITY`, `FND_AI_GOING_CONCERN`, `FND_AI_NARRATIVE_INCONSISTENCY`, `FND_AI_OTHER`.

## 6. Message templates
Kept next to the catalogue, e.g.:
- `FND_REC_DECLARED_REVENUE_MISMATCH`: title "Verified revenue below declared revenue"; description "Declared monthly revenue is ₹{declared}. Operating credits in bank statements average ₹{observed} per month over {window_months} months ({difference_pct}%), beyond the {tolerance}% tolerance."
Format INR with Indian grouping in descriptions (`₹5,00,000.00`); `values` keep plain strings.

## 7. Tests and acceptance (P1-10 and later)
For every code: one test that triggers it (including exactly-at-threshold boundary behaviour: thresholds are **strict** `>`/`<` as written above) and one that doesn't; severity escalation tests; citation presence tests; neutral-language test (no banned words — R-15 list) over all templates.

## 7a. Implementation notes (P1-10)
- **Verified:**
  - **End to end against the synthetic generator's planted findings** (extract → ground-truth labels → metrics → reconcile): **100/100 cases exact** (seeds 21 and 8). Every planted and incidental code is raised, nothing extra, across 12 codes (revenue mismatch, undisclosed EMI, non-operating, owner capital, cash, bounces, round trips, insufficient history, FOIR, income not computable, name mismatch, missing document).
  - 49 unit tests (`tests/unit/test_reconciliation.py`): trigger and at-threshold non-trigger for every Phase-1 code, severity escalation, citations, overrides, a neutral-language scan of every template, INR formatting.
  - 2 real-Postgres tests: citations resolve to real document pages and transactions; re-runs; identity sources.
  - 5 deliberate code breaks, each caught.
- **Codes not built yet:** Phase 2/3 codes (turnover, GST/ITR, DSCR, bureau, multiple PANs), the vision codes (P1-15), and `FND_SYS_*` (raised by M12 nodes, P1-11).
- **Citations:**
  - `FindingCitation` = document + page (+ transaction) **or** a `field` (`manifest` for missing documents, `submission_files` + `file_id` for invalid/duplicate files, `submission_pages` + page for pages outside any document);
  - a finding without evidence gets `field: manifest` (never zero citations);
  - at most 20 transaction citations (10 for revenue/concentration);
  - stored in `findings.citations` as JSON.
- **Severity:** escalations as specified (bounces, FOIR, revenue, unknown-page share, type-mismatch kind; missing documents from `required_documents[].severity_if_missing`), then the profile's `severity_overrides`. **Stored severity is post-override** (M11 applying overrides again is idempotent).
- **Thresholds:** from the profile, strict as written. Two values that M09 fixed in its text are now profile fields with those defaults (D-050): `tolerances.declared_revenue_understated_pct` (50) and `limits.owner_capital_inflow_min` (₹1,00,000, inclusive `≥`). The 10% unknown-page escalation stays a constant (document quality, not credit).
- **Revenue:** declared = 0 with verified > 0 → `UNDERSTATED`, with no `difference_pct` and "declared as zero" in the description. No revenue findings when there is no window; `INCOME_NOT_COMPUTABLE` covers that case.
- **Identity:**
  - the name check compares the bank account holder with the business and applicant names (max ratio, normalised: M/S, PVT, LTD, &, punctuation);
  - PAN/GSTIN are harvested **only from KYC/ITR/GST_RETURN pages** (D-051). GSTIN characters 3–12 are compared as a PAN;
  - each distinct mismatching value is raised once.
- **Service:** `reconcile_and_store(db, analysis_run_id, application_id, submission_id, spec, metrics)` builds the manifest facts from DB rows (missing required = profile required − present types; unknown pages = pages of UNKNOWN documents; image-only pages; duplicate files from page signals; invalid files), replaces the run's **RULE** findings (SYSTEM/AI rows are kept), and does not commit.

## 8. Dependencies
M05, M06, M08, M11 (parameters). Consumers: M11 (tiering), M12, M13.
