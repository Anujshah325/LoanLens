# M13 — Decisions & Credit Memo

| Status | Phase | Code |
|---|---|---|
| DONE (P1-12; LLM narrative P4-01 & delivery log P4-03 in Phase 4) | 1 (P1-12); LLM narrative 4 (P4-01); webhooks hardening 4 (P4-03) | `app/services/decision_service.py`, `app/services/memo.py`, `app/services/review_package.py`, `app/services/webhooks.py`, `app/tasks/webhooks.py`, `app/api/routers/reviews.py` |

## 1. Purpose
Give the underwriter one **review package**, accept their **decision** (APPROVE → `REFERRED_FOR_SANCTION`, REJECT → `REJECTED` — D-009), and produce a **credit memo** that records what was found and decided.

## 2. Responsibilities
- Build the review package read model.
- Validate and accept decisions; hand them to the workflow (M12) to record.
- Generate draft memo at `evaluate_policy`, final memo at `record_decision`.
- Notify the lender's system via webhook (optional).

## 3. Current implementation (legacy)
`WorkflowOrchestrationService.resume` streams `Command(resume=...)`, writes a `strict_audit_ledger` row for both outcomes, returns "Transaction Committed"; `execute_state_change` only logs (BUG-04). Webhook: fire-and-forget `httpx` POST without signature on workflow start.

## 4. Target design
### 4.1 Review package (`GET /applications/{id}/review`)
```json
{
  "application": { "...": "ApplicationView (M03)" },
  "analysis_run": { "id": "…", "status": "AWAITING_DECISION", "policy_profile_key": "…", "policy_version": "1.0.0",
                    "prompt_versions": {…}, "llm_provider": "…", "llm_model": "…" },
  "risk_tier": 3,
  "tier_reasons": [ { "source": "SEVERITY", "ref": "FND_REC_DECLARED_REVENUE_MISMATCH", "tier": 3 } ],
  "comments_required": true,
  "manifest": { "...": "M05 Manifest" },
  "key_metrics": { "verified_monthly_revenue": "312450.75", "declared_monthly_revenue": "500000.00",
                   "foir_ratio": "0.612000", "detected_emi_total": "85000.00", "bounce_count": 2, "window_months": 12, "…": "…" },
  "findings": [ { "...": "Finding with citations, ordered CRITICAL→LOW" } ],
  "memo_draft_markdown": "…"
}
```
Key metrics list is fixed in code (`REVIEW_KEY_METRICS`) and extended per phase.

### 4.2 Decision flow
`POST /applications/{id}/decision {decision, comments, analysis_run_id}` (API_SPEC §2.5):
1. Auth: `UNDERWRITER`, not creator (M02).
2. Lock application (`FOR UPDATE`); status must be `IN_REVIEW`; `analysis_run_id` must be the current run with status `AWAITING_DECISION` → else `ERR_STALE_ANALYSIS` / `ERR_INVALID_STATE`.
3. Comments required if `risk_tier >= profile.review.comments_required_from_tier` (non-empty after trimming, ≤ 2000 chars).
4. Enqueue `loanlens.workflow.resume_analysis(run_id, {"decision", "comments", "reviewer_id"})`; return `202`.
5. In the graph, `record_decision` calls `decision_service.record_decision(run_id, payload)`:
   - Insert `decisions` row (unique per run → idempotent).
   - Generate final memo (version n+1, linked to decision).
   - `transition(application, REFERRED_FOR_SANCTION | REJECTED)` (M03).
   - Run → `COMPLETED`.
   - Audit `DECISION_RECORDED` with `comments_hash` (SHA-256 of comments), `memo_hash`, `findings_digest`, `set_checksum`.
   - Webhook.
All DB writes in step 5 happen in one transaction; the audit event is appended in the same transaction (M14 supports this).

### 4.3 Credit memo (`memo.py`)
Phase 1 — **deterministic template** (no LLM), Markdown:
```
# Credit Review Memo — {business_name}
Application: {external_ref or id} · Profile: {profile_key} v{version} · Submission v{version_no} (SHA-256 {checksum[:12]}…)
Prepared: {timestamp UTC} · Analysis run: {run_id}

## Summary
Risk tier: {tier} — {top reason titles}
Decision: {APPROVED → Referred for sanction | REJECTED | Pending} by {reviewer display name} on {date}
Underwriter comments: {comments or "—"}

## Declared vs verified
| Item | Declared | Verified | Difference |
(revenue, EMIs, turnover where available — values from metrics)

## Key metrics
(table of REVIEW_KEY_METRICS)

## Findings
### CRITICAL / HIGH / MEDIUM / LOW
- **{title}** ({code}) — {description} — Evidence: p.{page}[, txn {short id}] …

## Documents received
(manifest table; missing required documents; unknown/image-only pages)

## Method
Numbers computed by LoanLens engine v{x}; AI used for: page classification fallback, transaction classification (prompt {v}), …
```
- All numbers are inserted from metrics/findings by code (R-09). Indian number formatting for display.
- `content_hash = sha256(content_markdown)`.
Phase 4 (P4-01) — LLM writes the **Summary narrative** paragraph only, from a fact sheet of keys; placeholders like `{{metric:verified_monthly_revenue}}` are substituted by code; a check rejects any digit sequences in the LLM text that are not placeholders.

### 4.4 Webhooks (`webhooks.py`)
On status changes to `IN_REVIEW`, `REFERRED_FOR_SANCTION`, `REJECTED`, `FAILED` (enqueued after commit from `evaluate_policy`, `record_decision`, `fail_run`, and `ingestion_service._fail`): if `WEBHOOK_URL` is set, enqueue `loanlens.webhooks.deliver(event)` — body per API_SPEC §2.9, header `X-LoanLens-Signature: sha256=<hmac>`, timeout 10 s, 3 retries (30 s, 2 min, 10 min). Never blocks or fails the workflow; failures logged. Delivery log table is P4-03.

## 5. Configuration
`WEBHOOK_URL`, `WEBHOOK_SECRET`; profile `review.comments_required_from_tier`.

## 6. Edge cases
- Two underwriters decide simultaneously → row lock + unique decision per run → second gets `ERR_INVALID_STATE`.
- Decision submitted, then a new submission arrives before the resume task runs → resume task sees run `SUPERSEDED` and does nothing; the API already returned 202 — the decision is **not** recorded; the underwriter sees the application back in PROCESSING. (Document in API response docs.)
- Memo generation failure → decision is still recorded; memo marked missing; `FND_SYS_*` not applicable post-decision — log ERROR and expose `memo_status: "FAILED"`; regenerate endpoint is post-MVP.

## 7. Tests and acceptance (P1-12)
Review package shape; each decision validation error; happy paths for both outcomes; idempotent resume; memo contains every finding and citation and no numbers absent from metrics/findings; webhook signature test.

## 8. Dependencies
M02, M03, M08, M09, M11, M12, M14.
