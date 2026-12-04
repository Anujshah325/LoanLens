# API_SPEC.md — Target REST API

> Base path `/api/v1` (except `/health`, `/ready`). JSON, snake_case. Auth: header `X-API-Key` (M02). Conventions: [CODING_STANDARDS.md](CODING_STANDARDS.md) §10. Legacy endpoints are listed in [CURRENT_STATE.md](CURRENT_STATE.md) §3 and are removed in P1-14 (after user approval).
> Money and ratios are sent and returned as **strings** (e.g. `"500000.00"`, `"0.452000"`) to preserve `Decimal` precision. Timestamps are ISO-8601 UTC. IDs are UUID strings.

---

## 1. Roles per endpoint
| Endpoint group | ADMIN | UNDERWRITER | INTAKE |
|---|---|---|---|
| Health/ready | public | public | public |
| Caller identity (`/auth/me`) | ✔ | ✔ | ✔ |
| Create/list/read applications | ✔ | read only | ✔ (create, read own) |
| Submissions (upload, complete, list) | ✔ | read only | ✔ |
| Review package, manifest, transactions, metrics, findings, memo | ✔ | ✔ | — |
| Decision | — | ✔ (not on applications they created, D-024) | — |
| Retry failed application | ✔ | — | ✔ |
| Audit read / verify | ✔ | ✔ | — |
| Policies read | ✔ | ✔ | ✔ |
| Reviewer admin | ✔ | — | — |

## 2. Endpoints

### 2.1 Health
| Method | Path | Response |
|---|---|---|
| GET | `/health` | `200 {"status":"ok","version":"x.y.z"}` — process alive (no dependencies checked) |
| GET | `/ready` | `200 {"status":"ready","database":"ok","storage":"ok","checkpointer":"postgres|memory"}`; `503` with the failing component when DB/storage unreachable |

### 2.2 Applications (M03)
**POST `/applications`** → `201`
```json
{
  "external_ref": "LOS-2026-000123",
  "policy_profile_key": "working_capital_small",
  "business_name": "Shree Ganesh Traders",
  "applicant_name": "Synthetic Person",
  "declared_pan": "ABCDE1234F",
  "declared_gstin": "27ABCDE1234F1Z5",
  "requested_amount": "1500000.00",
  "requested_tenure_months": 24,
  "requested_interest_rate_annual": "0.165000",
  "declared_monthly_revenue": "500000.00",
  "declared_annual_turnover": "6000000.00",
  "declared_existing_emi_total": "25000.00",
  "loan_purpose": "Working capital"
}
```
Response: full `Application` object (all columns of `loan_applications` + `latest_submission` summary + `current_analysis_run` summary). Errors: `ERR_VALIDATION`, `ERR_POLICY_PROFILE_NOT_FOUND`, `ERR_TICKET_OUT_OF_RANGE` (amount/tenure outside profile range → **422**, not a finding, because the profile cannot apply), `ERR_DUPLICATE_EXTERNAL_REF` (409).

**GET `/applications`** `?status=&policy_profile_key=&min_tier=&limit=&cursor=` → list ordered by (risk_tier desc, created_at asc) when `status=IN_REVIEW`, else created_at desc.

**GET `/applications/{application_id}`** → `Application`.

**PATCH `/applications/{application_id}`** — only in `DRAFT`; same fields as create. `ERR_INVALID_STATE` otherwise.

**POST `/applications/{application_id}/retry`** — only in `FAILED`; re-enqueues processing of the latest submission → `202`.

### 2.3 Submissions (M04)
A submission is a set of files (D-031). Two ways to fill it, which can be mixed:
- **Combined:** one PDF with all documents, no label → auto-split (M05).
- **One by one:** one file per document (PDF, JPEG or PNG), each with `declared_doc_type` → label verified (M05).

**Step 1 — open a submission. POST `/applications/{application_id}/submissions`** → `201`
```json
{ "carry_forward_from_submission_id": "uuid | null" }
```
Creates a new version in `PENDING_UPLOAD`. With `carry_forward_from_submission_id`, all valid files of that earlier submission are copied in by reference (no re-upload) — used when the borrower adds or replaces one document. The body is optional. Response: the submission view (same shape as `GET …/submissions/{submission_id}`: `id`, `version_no`, `status`, `carried_forward_from`, `file_count`, …, `files: [ …carried files… ]`).
Allowed when application is `DRAFT`, `SUBMITTED`, `PROCESSING`, `IN_REVIEW`, `FAILED`. Terminal states → `ERR_APPLICATION_IMMUTABLE` (409). Only one open (`PENDING_UPLOAD`) submission per application → else `ERR_INVALID_STATE`.

**Step 2 — add files. POST `/applications/{application_id}/submissions/{submission_id}/files/presigned-url`** → `201` (repeat per file)
```json
{ "original_filename": "hdfc_apr_sep.pdf", "content_type": "application/pdf", "declared_doc_type": "BANK_STATEMENT" }
```
`content_type` ∈ {`application/pdf`, `image/jpeg`, `image/png`} (**images accepted from P1-15**; until then `ERR_UNSUPPORTED_FILE_TYPE`); `declared_doc_type` optional (omit for a combined PDF; `UNKNOWN` is rejected). Response:
```json
{ "file_id": "uuid", "file_index": 3, "upload": { "url": "...", "fields": { "...": "..." } }, "expires_in_seconds": 3600, "max_bytes": 26214400 }
```
Errors: `ERR_UNSUPPORTED_FILE_TYPE` (422), `ERR_TOO_MANY_FILES` (422, > `MAX_FILES_PER_SUBMISSION`), `ERR_INVALID_STATE` (submission not open).

**DELETE `/applications/{application_id}/submissions/{submission_id}/files/{file_id}`** — only while the submission is open; removes the file from this version (a carried-forward file is just unlinked; storage objects are never deleted — R-19). Used to replace a wrong document.

**Step 3 — complete. POST `/applications/{application_id}/submissions/{submission_id}/complete`** → `202 {"submission_id":"...","status":"RECEIVED"}`. Checks every file exists in storage (HEAD) and the submission has ≥ 1 file, records sizes, computes nothing heavy, supersedes older submissions/runs (D-014), enqueues ingestion. Errors: `ERR_NO_FILES`, `ERR_UPLOAD_NOT_FOUND` (lists missing `file_id`s), `ERR_INVALID_STATE`.

**Dev/local: POST `/applications/{application_id}/submissions/{submission_id}/files/upload`** (multipart `file`, form fields `declared_doc_type?`) — enabled only when `ENABLE_LOCAL_UPLOAD=true`; otherwise `404`. Replaces step 2 for one file.

**GET `/applications/{application_id}/submissions`** → all versions. **GET `…/submissions/{submission_id}`** → submission with its files (status, content type, declared type, checksum, page_count, first_page_number, failure code).

### 2.4 Review data (M05–M13)
All take optional `?analysis_run_id=` (default: current run of the latest submission).

| Method | Path | Returns |
|---|---|---|
| GET | `/applications/{id}/manifest` | documents: `doc_type, page_start, page_end, confidence, extraction_status, summary`; `missing_required_documents`; `unclassified_pages` |
| GET | `/applications/{id}/transactions` | paginated transactions with category, confidence, balance_check_ok, page_number; filters `?category=&direction=&from=&to=` |
| GET | `/applications/{id}/metrics` | aggregates + monthly series |
| GET | `/applications/{id}/findings` | findings ordered by severity desc; filter `?severity=&source=` |
| GET | `/applications/{id}/review` | **review package**: application, declared figures, manifest, key metrics, findings, risk tier + reasons, draft memo, required-comment flag, analysis run info |
| GET | `/applications/{id}/memo` | latest memo (markdown) for the run |
| GET | `/applications/{id}/pages/{page_number}` | page text + classification + `text_method` + source file and page-in-file (for citation look-up) |

### 2.5 Decision (M13)
**POST `/applications/{application_id}/decision`** → `202`
```json
{ "decision": "APPROVED", "comments": "Revenue verified against GST; EMI disclosed late but acceptable.", "analysis_run_id": "uuid" }
```
- `analysis_run_id` is **required** and must equal the current run (prevents deciding on stale analysis) → else `ERR_STALE_ANALYSIS` (409).
- Application must be `IN_REVIEW` → else `ERR_INVALID_STATE` (409).
- Comments required when the run's tier >= profile `review.comments_required_from_tier` → `ERR_COMMENTS_REQUIRED` (422).
- Reviewer must be `UNDERWRITER` and not the creator of the application → `ERR_FORBIDDEN` (403).
- Response: `{"status":"ACCEPTED","application_id":"...","expected_status":"REFERRED_FOR_SANCTION"}`; final state visible via GET application.

### 2.6 Audit (M14)
| Method | Path | Returns |
|---|---|---|
| GET | `/applications/{id}/audit` | that application's events in seq order |
| GET | `/audit/verify` | `?from_seq=&to_seq=` (default whole chain) → `{"chain_intact": bool, "events_checked": n, "first_broken_seq": n|null, "problems": [{"seq", "problem": "HASH_MISMATCH|PREV_LINK_MISMATCH|PAYLOAD_HASH_MISMATCH|SEQ_GAP"}]}` |
| GET | `/applications/{id}/audit/verify` | verifies the whole chain up to the application's last event and reports that application's events |

### 2.7 Policies (M11)
| Method | Path | Returns |
|---|---|---|
| GET | `/policies` | active profiles: key, version, name, ticket range, tenure range, required documents |
| GET | `/policies/{profile_key}` | full active profile content + hash; `?version=` for older. Unknown key/version → **404** `ERR_NOT_FOUND` (D-034) |

### 2.8 Auth & Admin (M02)
| Method | Path | Body / returns |
|---|---|---|
| GET | `/auth/me` | authenticated reviewer profile (`id`, `display_name`, `email`, `role`, `is_active`, timestamps; never keys) |
| POST | `/admin/reviewers` | `{display_name, email?, role}` → `201` with `api_key` **shown once** |
| GET | `/admin/reviewers` | list (never keys) |
| POST | `/admin/reviewers/{id}/rotate-key` | → new key shown once; old key invalid immediately |
| POST | `/admin/reviewers/{id}/deactivate` | → `200` |

Bootstrap: on startup, if no ADMIN reviewer exists and `BOOTSTRAP_ADMIN_API_KEY` is set, create an ADMIN with that key (hash stored) and log a warning to rotate it.

### 2.9 Webhooks (optional, M13)
If `WEBHOOK_URL` is set, LoanLens POSTs on application status changes to `IN_REVIEW`, `REFERRED_FOR_SANCTION`, `REJECTED`, `FAILED`:
```json
{ "event": "APPLICATION_STATUS_CHANGED", "application_id": "...", "external_ref": "...", "status": "REFERRED_FOR_SANCTION", "risk_tier": 3, "occurred_at": "..." }
```
Header `X-LoanLens-Signature: sha256=<HMAC-SHA256(body, WEBHOOK_SECRET)>`. 10 s timeout, 3 retries with backoff via Celery; failures logged, never block the workflow.

## 3. Errors
Envelope (all non-2xx):
```json
{ "error": { "code": "ERR_INVALID_STATE", "message": "Application is REJECTED; decisions are not allowed.", "request_id": "…", "details": { "current_status": "REJECTED" } } }
```
| Code | HTTP | Meaning |
|---|---|---|
| `ERR_UNAUTHENTICATED` | 401 | Missing API key |
| `ERR_INVALID_API_KEY` | 403 | Unknown/inactive key |
| `ERR_FORBIDDEN` | 403 | Role not allowed / segregation of duties |
| `ERR_NOT_FOUND` | 404 | Resource doesn't exist (or not visible) |
| `ERR_VALIDATION` | 422 | Request body invalid (details lists fields) |
| `ERR_POLICY_PROFILE_NOT_FOUND` | 422 | Unknown/inactive profile key |
| `ERR_TICKET_OUT_OF_RANGE` | 422 | Amount/tenure outside the profile's range |
| `ERR_COMMENTS_REQUIRED` | 422 | Tier requires comments |
| `ERR_DUPLICATE_EXTERNAL_REF` | 409 | external_ref already used |
| `ERR_INVALID_STATE` | 409 | Transition not allowed from current status |
| `ERR_APPLICATION_IMMUTABLE` | 409 | Application already decided |
| `ERR_STALE_ANALYSIS` | 409 | Decision references a run that is not current |
| `ERR_UPLOAD_NOT_FOUND` | 409 | Complete called but object(s) not in storage |
| `ERR_NO_FILES` | 422 | Complete called on an empty submission |
| `ERR_UNSUPPORTED_FILE_TYPE` | 422 | Content type not PDF/JPEG/PNG |
| `ERR_TOO_MANY_FILES` | 422 | More than `MAX_FILES_PER_SUBMISSION` files |
| `ERR_RATE_LIMITED` | 429 | slowapi limit hit |
| `ERR_STORAGE` | 502 | S3/MinIO error |
| `ERR_INTERNAL` | 500 | Unexpected; details hidden, request_id for logs |
Ingestion failure codes (not HTTP). **Per file** (`submission_files.failure_code`; the file is skipped, the rest continue, and M09 raises `FND_DOC_FILE_INVALID`): `ERR_FILE_INVALID` (bytes don't match the content type), `ERR_FILE_ENCRYPTED`, `ERR_FILE_TOO_LARGE`, `ERR_FILE_TOO_MANY_PAGES`, `ERR_IMAGE_TOO_SMALL` (below minimum resolution). **Per submission** (`submissions.failure_code`, application → FAILED): `ERR_NO_VALID_FILES` (every file invalid), `ERR_NO_READABLE_TEXT` (no page could be read by PDF text or vision), `ERR_SUBMISSION_TOO_MANY_PAGES` (total > `MAX_SUBMISSION_PAGES`), `ERR_STORAGE_DOWNLOAD`, `ERR_EXTRACTION_INTERNAL`.

## 4. Rate limits (defaults, configurable)
Create application 30/min · presigned/upload 20/min · complete 20/min · decision 30/min · verify 10/min · admin 10/min · reads 120/min.
