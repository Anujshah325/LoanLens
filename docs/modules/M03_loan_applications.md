# M03 — Loan Applications

| Status | Phase | Code |
|---|---|---|
| DONE | 1 (P1-04) | `app/api/routers/applications.py`, `app/services/application_service.py`, `app/repositories/applications_repo.py`, `app/domain/models.py` |

## 1. Purpose
Represent one loan request with the borrower's **declared figures** and the selected **policy profile**, and own the application **lifecycle state machine**. Declared figures are the baseline that everything else is checked against.

## 2. Responsibilities
- Create / read / list / patch (DRAFT only) applications.
- Validate declared data (formats, ranges, profile ticket/tenure range).
- Enforce the state machine ([DATA_MODEL.md](../DATA_MODEL.md) §3.1) through one function.
- Provide the "current analysis run" and "latest submission" pointers for read models.
- Emit `APPLICATION_CREATED` audit events.

Out of scope: uploads (M04), analysis (M12), decisions (M13 — but M13 calls M03's transition function).

## 3. Current implementation (legacy)
None. Legacy code identifies borrowers by a free-text `borrower_id` on `document_evidence` and in workflow state.

## 4. Target design
### 4.1 Domain model (`app/domain/application.py`)
```python
class DeclaredFigures(BaseModel):  # extra="forbid"
    requested_amount: Decimal          # > 0
    requested_tenure_months: int       # > 0
    requested_interest_rate_annual: Decimal | None  # 0 < r < 1
    declared_monthly_revenue: Decimal  # >= 0
    declared_annual_turnover: Decimal | None
    declared_existing_emi_total: Decimal = Decimal("0")  # >= 0

class ApplicationCreate(BaseModel):  # API input, extra="forbid"
    external_ref: str | None
    policy_profile_key: str
    business_name: str  # 1..300
    applicant_name: str  # 1..200
    declared_pan: str | None    # ^[A-Z]{5}[0-9]{4}[A-Z]$ (uppercase before validating)
    declared_gstin: str | None  # ^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$
    loan_purpose: str | None    # <= 500
    # + DeclaredFigures fields (flattened in the API)
```
Money arrives as strings in JSON and is parsed to `Decimal` (reject floats in JSON for money fields — Pydantic `strict` on Decimal or a custom validator).

Cross-field validation: if both PAN and GSTIN are given, GSTIN characters 3–12 must equal the PAN → else `ERR_VALIDATION` (`details.field = "declared_gstin"`).

### 4.2 Profile validation
At create/patch: profile must exist and be active (M11 `get_active_profile(key)`), and `requested_amount` within `ticket_size.min..max`, tenure within `tenure_months.min..max` → else `ERR_TICKET_OUT_OF_RANGE`. The application stores the **key**; the exact profile version is pinned per analysis run (M12) so a profile update applies to the next run, never retroactively.

### 4.3 State machine (`application_service.transition`)
```python
ALLOWED: dict[ApplicationStatus, set[ApplicationStatus]] = {
  DRAFT: {SUBMITTED},
  SUBMITTED: {PROCESSING, FAILED},
  PROCESSING: {IN_REVIEW, FAILED, PROCESSING},   # PROCESSING→PROCESSING = restart on new submission
  IN_REVIEW: {REFERRED_FOR_SANCTION, REJECTED, PROCESSING},
  FAILED: {PROCESSING},
  REFERRED_FOR_SANCTION: set(), REJECTED: set(),
}
async def transition(db, application_id, to: ApplicationStatus, *, actor, reason: str) -> Application
```
- Uses `SELECT … FOR UPDATE` on the application row to avoid races (two decisions, decision vs new submission).
- Sets timestamps (`submitted_at` first time to SUBMITTED, `decided_at` on terminal).
- Invalid → `InvalidStateError` with `current_status`, `requested_status`.
- All status changes go through this function — no direct `status =` assignments elsewhere.
- Emits webhook (M13) when moving to `IN_REVIEW`, `REFERRED_FOR_SANCTION`, `REJECTED`, `FAILED`.

### 4.4 Read model
`ApplicationView` = application columns + `latest_submission {id, version_no, status, page_count}` + `current_analysis_run {id, status, risk_tier}` + `decision {decision, reviewer_id, decided_at}` when terminal.

### 4.5 Endpoints
As [API_SPEC.md](../API_SPEC.md) §2.2. Listing for underwriters (`status=IN_REVIEW`) sorts by `risk_tier DESC, created_at ASC` (highest risk, oldest first).

### 4.6 Audit
`APPLICATION_CREATED` payload: `application_id`, `policy_profile_key`, `external_ref`, `declared` (all declared figures as strings), `declared_pan`, `declared_gstin`. (PII in the ledger is acceptable for synthetic data; revisit in P4-05.)

## 5. Configuration
Rate limit `RATE_LIMIT_CREATE_APPLICATION` (default 30/minute).

## 6. Edge cases
- `external_ref` duplicate → 409 `ERR_DUPLICATE_EXTERNAL_REF`.
- PATCH outside DRAFT → `ERR_INVALID_STATE` (declared figures are frozen once submitted, because findings depend on them).
- Profile deactivated after application creation → existing applications keep working with the latest **active version of that key**; if the key has no active version at analysis time → `FND_SYS_POLICY_UNAVAILABLE` system finding and run fails to `FAILED` (needs admin).

## 7. Tests and acceptance (P1-04)
- Validation: PAN/GSTIN formats, PAN-GSTIN consistency, money as strings, negative values, ranges vs profile.
- Every allowed and forbidden transition (parametrised); concurrency test for `FOR UPDATE` (two transitions) with a real Postgres when available.
- Read model contents; list sorting; INTAKE sees only own applications.

## 7a. Implementation notes (P1-04 + review)
- Verified on real Postgres 15 (20 end-to-end checks):
  - create, plus the 409/422/403 errors;
  - INTAKE visibility (404 for other users' applications, in GET and in the list);
  - PATCH rules;
  - IN_REVIEW order (tier desc, oldest first) across cursor pages, with the latest run's tier winning over an older superseded run;
  - the `min_tier` filter;
  - concurrent decisions: `FOR UPDATE` lets exactly one win, and the other gets `ERR_INVALID_STATE`.
- **PATCH is audited** (`APPLICATION_UPDATED`, D-036). Changed fields are recorded old → new in the same transaction; a no-op patch writes nothing.
- A unique-violation is mapped to `ERR_DUPLICATE_EXTERNAL_REF` **only** when it names `uq_loan_applications_external_ref`. Any other integrity error surfaces as `ERR_INTERNAL`.
- **Not wired yet:** `_emit_status_webhook` exists but is not called. It must run **after commit** via a Celery task (M13 §4.4), never inside `transition()` while the row lock is held. Wire it in P1-11/P1-12.
- `POST /applications/{id}/retry` (reworked in P1-05, D-037) uses the newest submission that isn't an open upload. A FAILED one is reset to RECEIVED and re-ingested (`loanlens.ingestion.process_submission`); a PROCESSED one only re-sends `loanlens.workflow.run_analysis`.

## 8. Dependencies
M01, M02, M11 (profile lookup), M14 (audit), M13 (webhook helper).
