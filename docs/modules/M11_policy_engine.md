# M11 — Policy Engine (Profiles and Risk Tier)

| Status | Phase | Code |
|---|---|---|
| DONE (P1-03; legacy `run_risk_tiering` still used by the legacy graph until P1-11) | 1 (P1-03) | `app/engine/policy.py` (pure), `app/engine/catalogue.py`, `app/services/policy_service.py` (load/snapshot), `app/api/routers/policies.py`, `policies/profiles/*.yaml` |

## 1. Purpose
Make credit rules **lender-owned data** (R-13, D-006): each loan product is a versioned YAML **policy profile** that defines ticket/tenure ranges, required documents, metric parameters, tolerances, limits, severity overrides and tier rules. The engine turns findings + metrics into a **risk tier 1–4** with explicit reasons.

## 2. Responsibilities
- YAML schema (Pydantic, `extra="forbid"`), loading, validation, hashing, DB snapshot (`policy_profiles`).
- Providing parameters to M05 (required documents), M06 (extraction thresholds), M08 (metric params), M09 (tolerances/limits/severity), M10 (AI severity map), M13 (comments rule).
- Tier computation with reasons.

Out of scope: editing profiles through the API (files are edited and deployed; an admin UI is post-MVP).

## 3. Profile schema (YAML)
```yaml
profile_key: working_capital_small        # [a-z0-9_]+, unique
version: "1.0.0"                           # semver; bump on ANY change
name: "Working capital — small ticket (EXAMPLE VALUES)"
description: "Example profile shipped with LoanLens. Lenders must set their own values."
currency: INR
ticket_size: { min: "200000.00", max: "5000000.00" }
tenure_months: { min: 6, max: 36 }
default_interest_rate_annual: "0.180000"

required_documents:                        # drives M05 completeness + FND_DOC_MISSING_REQUIRED
  - { type: BANK_STATEMENT, severity_if_missing: CRITICAL }
  - { type: GST_RETURN,     severity_if_missing: HIGH }
  - { type: ITR,            severity_if_missing: MEDIUM }

extraction:
  balance_ok_min: "0.98"                   # EXTRACTED threshold
  balance_ok_partial_min: "0.90"           # below → FAILED

metrics:
  analysis_window_months: 12
  min_months_required: 6
  count_cash_deposits_as_revenue: false
  income_margin_ratio: "1.00"
  emi_min_occurrences: 3
  emi_amount_tolerance_pct: "2"
  round_trip_days: 3
  round_trip_tolerance_pct: "5"
  round_trip_min_amount: "50000.00"
  citation_min_amount: "10000.00"

tolerances:
  declared_revenue_pct: "15"
  declared_revenue_critical_pct: "40"
  emi_abs: "2000.00"
  emi_pct: "10"
  declared_turnover_pct: "20"
  gst_bank_ratio_min: "0.70"
  gst_bank_ratio_max: "1.30"
  itr_gst_pct: "15"
  financials_gst_pct: "15"
  declared_revenue_understated_pct: "50"   # optional, default 50 (D-050)

limits:
  foir_max: "0.50"
  foir_critical: "0.70"
  dscr_min: "1.25"
  non_operating_credit_ratio_max: "0.25"
  cash_deposit_ratio_max: "0.30"
  bounce_count_medium: 1
  bounce_count_high: 3
  negative_balance_days_max: 5
  abb_to_emi_min: "1.5"
  revenue_volatility_max: "0.50"
  customer_concentration_max: "0.50"
  unclassified_ratio_max: "0.10"
  dpd_high: 30
  dpd_critical: 90
  enquiries_6m_max: 6
  gst_late_filings_max: 3
  owner_capital_inflow_min: "100000.00"     # optional, default 1,00,000 (D-050)

severity_overrides:                        # optional: change default severity of a finding code
  FND_BANK_HIGH_CASH_DEPOSITS: HIGH

ai_findings:                               # M10 final severity per AI code
  FND_AI_AUDITOR_QUALIFICATION: HIGH
  FND_AI_GOING_CONCERN: CRITICAL
  FND_AI_RELATED_PARTY: MEDIUM
  FND_AI_CONTINGENT_LIABILITY: MEDIUM
  FND_AI_NARRATIVE_INCONSISTENCY: MEDIUM
  FND_AI_OTHER: LOW

tier_rules:                                # evaluated in addition to severity mapping
  - id: R_FOIR_HARD_LIMIT
    description: "FOIR above critical limit"
    when: { metric: foir_ratio, op: gt, value: "0.70" }
    tier_floor: 4
  - id: R_ANY_IDENTITY_ISSUE
    when: { finding_category: IDENTITY }
    tier_floor: 4
  - id: R_THIN_HISTORY
    when: { metric: window_months, op: lt, value: "6" }
    tier_floor: 3

review:
  comments_required_from_tier: 3          # M13: comments mandatory at/above this tier
  sla_hours_by_tier: { "1": 72, "2": 48, "3": 24, "4": 12 }   # informational for queue ordering/UI
```
### 3.1 Condition grammar (D-019 — no expressions, no eval)
`when` is exactly one of:
- `{ metric: <metric_key>, op: <gt|gte|lt|lte|eq|ne>, value: "<decimal>" }` — compares the aggregate metric (period null). If the metric value is None, the condition is **false** and the rule is recorded as `not_evaluable` (M09 separately reports non-computable metrics).
- `{ finding_code: <FND_*> }` — true if a finding with that code exists.
- `{ finding_category: <category> }` — true if any finding in that category exists.
- `{ finding_severity_at_least: <Severity> }`.
- `{ all: [<condition>, ...] }` / `{ any: [<condition>, ...] }` — nesting depth ≤ 3.
Unknown keys, unknown metric keys (validated against the M08 catalogue) or unknown finding codes (validated against the M09 catalogue) are **load errors**.

## 4. Loading and versioning (`policy_service.py`)
1. At startup, read every `*.yaml` in `POLICY_PROFILES_DIR`; parse with `yaml.safe_load` (PyYAML — add dependency in P1-03 if not present, R-22); validate into `PolicyProfile`.
2. `content_hash = sha256(canonical_json(content))` (same canonical JSON as M14).
3. Upsert into `policy_profiles`: if (key, version) exists with a **different** hash → startup error "profile changed without version bump". New version → insert, mark active, deactivate older versions of the key, audit `POLICY_PROFILE_LOADED`.
4. A profile file removed from disk → its versions remain in DB (inactive) for historical runs.
5. `get_active_profile(key)`, `get_profile_by_id(id)` for runs.
Analysis runs store `policy_profile_id` (exact version) — reproducibility (R-14).

## 5. Tier computation (`policy.py`)
```python
def evaluate_tier(findings: list[Finding], metrics: dict[str, Decimal | None], profile: PolicyProfile) -> TierResult
class TierResult(BaseModel): tier: int; reasons: list[TierReason]   # TierReason{source: "SEVERITY"|"RULE"|"SYSTEM", ref: str, tier: int}
```
Algorithm:
1. Apply `severity_overrides` to findings (final severity stored on the finding).
2. Severity mapping: LOW→1, MEDIUM→2, HIGH→3, CRITICAL→4. Each finding contributes its mapped tier.
3. Each `tier_rules` entry whose `when` is true contributes `tier_floor`.
4. Any `SYSTEM` finding contributes 3 (R-12).
5. `tier = max(1, all contributions)`. Reasons = all contributions equal to the final tier first, then others (descending).
6. No findings at all → tier 1 with reason `{"source": "SEVERITY", "ref": "NO_FINDINGS", "tier": 1}`.
The tier never decides the outcome — every case goes to a human (D-012). It drives queue order, SLA and the comments-required rule.

## 6. Example profiles to ship (P1-03)
- `policies/profiles/working_capital_small.yaml` (above).
- `policies/profiles/term_loan_mid.yaml` (ticket ₹50 lakh–₹2 crore, tenure 12–60, requires BANK_STATEMENT, GST_RETURN, ITR, FINANCIAL_STATEMENT, BUREAU_REPORT; DSCR rule).
Both names/descriptions say **EXAMPLE VALUES** (R-13).

## 7. Tests and acceptance (P1-03)
- Schema: missing keys, extra keys, bad decimals, unknown metric/finding codes, nesting depth > 3 → load errors with clear messages.
- Version/hash rules.
- Each operator, `all`/`any`, None metric behaviour, severity overrides, system findings floor, empty findings → tier 1, reasons ordering.

## 7a. Implementation notes (P1-03)
- **Catalogues:** `app/engine/catalogue.py` holds `METRIC_KEYS` (M08 §4 aggregates) and `FINDING_CATALOGUE` (M09 §5, code → category + default severity). Profiles are validated against them. M08/M09/M10 must use these names; add new ones there in the same change.
- **Decimals must be quoted** in YAML. An unquoted `0.5` is rejected with a hint, because YAML would parse it as a float.
- **The hash covers the validated content, not the raw YAML** (`spec.model_dump(mode="json")` → canonical JSON). Comments and formatting never change it.
- **Sync rules:**
  - an existing version with the same hash and active → no-op;
  - an existing version with the same hash but inactive → re-activated (audit `action: REACTIVATED`). The file on disk is the source of truth, so rolling a file back re-activates the stored version;
  - a key missing from disk → all its versions deactivated, rows kept, WARNING logged. This is not an audit event type.
- **Startup:** files are validated before the DB connection, so an invalid profile stops startup in every environment. A "changed without version bump" error also stops startup. Other sync failures (e.g. DB not migrated) are logged and startup continues.
- `evaluate_tier` returns `final_severities` (post-override, aligned with the input) and `not_evaluable_metrics` alongside `tier` and `reasons`.
- `GET /policies/{profile_key}` returns **404** `ERR_NOT_FOUND` for an unknown key (D-034).

## 8. Dependencies
Domain enums, M08 metric catalogue, M09 finding catalogue (for validation). Consumers: M03, M05, M06, M08, M09, M10, M12, M13.
