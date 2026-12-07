# DATA_MODEL.md — Target Database Schema, Enums and State Machines

> Target schema for LoanLens (PostgreSQL 15+). Created through **Alembic** migrations (P0-07). Conventions: [CODING_STANDARDS.md](CODING_STANDARDS.md) §5 and §11. Legacy tables (`document_evidence`, `strict_audit_ledger`) remain untouched until the user approves removal (D-023).
>
> Type shorthand: `uuid` = UUID PK/FK, `money` = `NUMERIC(18,2)`, `ratio` = `NUMERIC(9,6)`, `ts` = `TIMESTAMPTZ` (UTC), `str(n)` = `VARCHAR(n)`. All `id` columns default to UUID4 generated in Python. All FKs `ON DELETE RESTRICT`. Every FK is indexed.

---

## 1. Enums (`app/domain/enums.py`, stored as VARCHAR + CHECK — D-025)

| Enum | Values |
|---|---|
| `ReviewerRole` | `ADMIN`, `UNDERWRITER`, `INTAKE` |
| `ApplicationStatus` | `DRAFT`, `SUBMITTED`, `PROCESSING`, `IN_REVIEW`, `REFERRED_FOR_SANCTION`, `REJECTED`, `FAILED` |
| `SubmissionStatus` | `PENDING_UPLOAD`, `RECEIVED`, `PROCESSING`, `PROCESSED`, `FAILED`, `SUPERSEDED` |
| `AnalysisRunStatus` | `RUNNING`, `AWAITING_DECISION`, `COMPLETED`, `FAILED`, `SUPERSEDED` |
| `DocumentType` | `BANK_STATEMENT`, `GST_RETURN`, `ITR`, `FINANCIAL_STATEMENT`, `BUREAU_REPORT`, `KYC`, `LOAN_STATEMENT`, `APPLICATION_FORM`, `OTHER`, `UNKNOWN` |
| `ClassificationMethod` | `RULE`, `LLM`, `DECLARED`, `NONE` |
| `TextMethod` | `PDF_TEXT`, `LLM_VISION`, `MIXED` (documents only), `NONE` |
| `SubmissionFileStatus` | `PENDING_UPLOAD`, `UPLOADED`, `VALID`, `INVALID` |
| `ExtractionStatus` | `PENDING`, `EXTRACTED`, `PARTIAL`, `FAILED`, `SKIPPED` |
| `TxnDirection` | `CREDIT`, `DEBIT` |
| `TxnCategory` | credits: `OPERATING_REVENUE`, `OWNER_CAPITAL`, `LOAN_DISBURSAL`, `SELF_TRANSFER`, `RELATED_PARTY_CREDIT`, `CASH_DEPOSIT`, `REFUND_REVERSAL`, `INTEREST_INCOME`, `OTHER_CREDIT`; debits: `EMI_REPAYMENT`, `SUPPLIER_PAYMENT`, `SALARY_PAYROLL`, `TAX_PAYMENT`, `RENT_UTILITIES`, `CASH_WITHDRAWAL`, `RELATED_PARTY_DEBIT`, `SELF_TRANSFER_OUT`, `BANK_CHARGES`, `BOUNCE_RETURN`, `OTHER_DEBIT`; both: `UNCLASSIFIED` |
| `Severity` | `LOW`, `MEDIUM`, `HIGH`, `CRITICAL` |
| `FindingSource` | `RULE`, `AI`, `SYSTEM` |
| `DecisionType` | `APPROVED`, `REJECTED` |
| `AuditorOpinion` | `UNQUALIFIED`, `QUALIFIED`, `ADVERSE`, `DISCLAIMER`, `UNKNOWN` |
| `GstReturnType` | `GSTR3B`, `GSTR1`, `OTHER` |
| `BureauAccountStatus` | `ACTIVE`, `CLOSED`, `SETTLED`, `WRITTEN_OFF`, `UNKNOWN` |
| `IdentityType` | `PAN`, `GSTIN`, `UDYAM`, `OTHER` |
| `MetricUnit` | `INR`, `RATIO`, `COUNT`, `MONTHS`, `DAYS` |
| `ActorType` | `REVIEWER`, `SYSTEM` |
| `AuditEventType` | see §4 |

## 2. Tables

### 2.1 `reviewers` (M02)
| Column | Type | Notes |
|---|---|---|
| id | uuid PK | |
| display_name | str(200) NOT NULL | |
| email | str(320) NULL | unique when not null |
| role | str(20) NOT NULL | `ReviewerRole` |
| api_key_prefix | str(12) NOT NULL UNIQUE | first 12 chars of the key, for lookup |
| api_key_hash | str(64) NOT NULL | SHA-256 hex of the full key |
| is_active | bool NOT NULL default true | |
| created_at | ts NOT NULL | |
| last_used_at | ts NULL | updated at most once per minute |
| deactivated_at | ts NULL | |

### 2.2 `policy_profiles` (M11)
| Column | Type | Notes |
|---|---|---|
| id | uuid PK | one row per (profile_key, version) |
| profile_key | str(100) NOT NULL | e.g. `working_capital_small` |
| version | str(20) NOT NULL | semver from the YAML |
| name | str(200) NOT NULL | |
| content | JSONB NOT NULL | parsed + validated YAML |
| content_hash | str(64) NOT NULL | SHA-256 of canonical JSON of `content` |
| is_active | bool NOT NULL | only one active version per `profile_key` |
| loaded_at | ts NOT NULL | |
UNIQUE(profile_key, version). Changing a YAML without bumping `version` but with a different hash is a startup error.

### 2.3 `loan_applications` (M03)
| Column | Type | Notes |
|---|---|---|
| id | uuid PK | |
| external_ref | str(100) NULL UNIQUE | lender's own application number |
| policy_profile_key | str(100) NOT NULL | must exist and be active at creation |
| status | str(30) NOT NULL | `ApplicationStatus` |
| business_name | str(300) NOT NULL | |
| applicant_name | str(200) NOT NULL | proprietor/director |
| declared_pan | str(10) NULL | validated format `^[A-Z]{5}[0-9]{4}[A-Z]$` |
| declared_gstin | str(15) NULL | validated format |
| requested_amount | money NOT NULL | > 0 |
| requested_tenure_months | int NOT NULL | > 0 |
| requested_interest_rate_annual | ratio NULL | e.g. 0.165000; if null, profile default is used |
| declared_monthly_revenue | money NOT NULL | >= 0 |
| declared_annual_turnover | money NULL | |
| declared_existing_emi_total | money NOT NULL default 0 | >= 0 |
| loan_purpose | str(500) NULL | |
| created_by | uuid FK reviewers | |
| created_at, updated_at | ts NOT NULL | |
| submitted_at | ts NULL | first successful submission |
| decided_at | ts NULL | |
Index: (status, created_at).

### 2.4 `submissions` (M04)
A submission is **one version of the application's document set**: one or more files (D-031).
| Column | Type | Notes |
|---|---|---|
| id | uuid PK | |
| application_id | uuid FK | |
| version_no | int NOT NULL | 1, 2, 3… per application; UNIQUE(application_id, version_no) |
| status | str(20) NOT NULL | `SubmissionStatus` (`PENDING_UPLOAD` = open, files can still be added) |
| carried_forward_from | uuid FK submissions NULL | previous version whose files were copied in |
| file_count | int NOT NULL default 0 | |
| page_count | int NULL | total pages across files (set during ingestion) |
| set_checksum | str(64) NULL | SHA-256 of the newline-joined, `file_index`-ordered list of file checksums — identifies the exact document set |
| failure_code | str(60) NULL | e.g. `ERR_NO_FILES` |
| failure_message | text NULL | |
| uploaded_by | uuid FK reviewers | |
| created_at | ts NOT NULL | |
| received_at, processed_at, superseded_at | ts NULL | |

### 2.4a `submission_files` (M04)
| Column | Type | Notes |
|---|---|---|
| id | uuid PK | |
| submission_id | uuid FK | |
| file_index | int NOT NULL | order within the submission (1-based); UNIQUE(submission_id, file_index) |
| storage_key | str(500) NOT NULL | `submissions/{application_id}/files/{file_id}.{pdf|jpg|png}`; carried-forward files reuse the original key |
| original_filename | str(300) NULL | sanitised |
| content_type | str(50) NOT NULL | `application/pdf`, `image/jpeg`, `image/png` |
| declared_doc_type | str(30) NULL | `DocumentType` label given by the uploader; NULL = unlabelled (auto-split) |
| status | str(20) NOT NULL | `PENDING_UPLOAD`, `UPLOADED`, `VALID`, `INVALID` |
| file_size_bytes | bigint NULL | |
| file_checksum | str(64) NULL | SHA-256 of raw bytes |
| page_count | int NULL | images = 1 |
| first_page_number | int NULL | this file's first page in the submission-wide page numbering |
| failure_code | str(60) NULL | per-file validation failure (`ERR_FILE_*`) |
| carried_from_file_id | uuid FK submission_files NULL | |
| created_at | ts NOT NULL | |
**Page numbering:** pages are numbered 1…N across the whole submission in `file_index` order (file 1 pages first, then file 2…). Citations use this submission-wide number; the UI/API can map it back to (file, page-in-file) via `first_page_number`.

### 2.5 `submission_pages` (M05)
| Column | Type | Notes |
|---|---|---|
| id | uuid PK | |
| submission_id | uuid FK | |
| page_number | int NOT NULL | 1-based across the submission; UNIQUE(submission_id, page_number) |
| file_id | uuid FK submission_files | source file |
| page_in_file | int NOT NULL | 1-based within the file |
| page_text | text NOT NULL | layout text or vision transcription ('' if none). PII — encrypted in P4-05 |
| char_count | int NOT NULL | |
| has_text_layer | bool NOT NULL | false → image file or scanned page |
| text_method | str(15) NOT NULL | `TextMethod`: `PDF_TEXT`, `LLM_VISION`, `NONE` (vision failed/disabled) |
| vision_confidence | NUMERIC(4,3) NULL | model-reported legibility for `LLM_VISION` pages |
| vision_prompt_version | str(20) NULL | prompt version used; with the file checksum it is the cache key for re-using transcriptions |
| detected_type | str(30) NOT NULL | `DocumentType` |
| confidence | NUMERIC(4,3) NOT NULL | 0–1 |
| method | str(10) NOT NULL | `ClassificationMethod` |
| signals | JSONB NOT NULL | matched keywords/patterns, for explainability |
| document_id | uuid FK documents NULL | set after grouping |

### 2.6 `documents` (M05/M06)
| Column | Type | Notes |
|---|---|---|
| id | uuid PK | |
| submission_id | uuid FK | |
| file_id | uuid FK submission_files | file the document came from (a document never spans two files) |
| doc_type | str(30) NOT NULL | `DocumentType` used for extraction |
| declared_doc_type | str(30) NULL | label from upload, if any |
| type_verified | bool NULL | true = detected type agrees with label; false = mismatch (finding); NULL = unlabelled |
| page_start, page_end | int NOT NULL | inclusive, submission-wide numbering |
| text_method | str(15) NOT NULL | `PDF_TEXT`, `LLM_VISION`, or `MIXED` |
| confidence | NUMERIC(4,3) NOT NULL | min of page confidences |
| extraction_status | str(20) NOT NULL | `ExtractionStatus` |
| extraction_summary | JSONB NOT NULL default '{}' | type-specific header data (see M06), e.g. bank name, masked account, period, opening/closing balance, format fingerprint, balance-check stats |
| extractor_version | str(20) NULL | |
| created_at | ts NOT NULL | |

### 2.7 `bank_transactions` (M06)
| Column | Type | Notes |
|---|---|---|
| id | uuid PK | |
| document_id | uuid FK | |
| submission_id | uuid FK | denormalised for queries |
| row_index | int NOT NULL | order within document; UNIQUE(document_id, row_index) |
| page_number | int NOT NULL | 1-based page in the submission |
| txn_date | date NOT NULL | |
| value_date | date NULL | |
| narration | text NOT NULL | multi-line joined with a space |
| reference | str(100) NULL | cheque/UTR/ref no. |
| direction | str(6) NOT NULL | `TxnDirection` |
| amount | money NOT NULL | > 0 |
| balance | money NULL | as printed (signed; overdraft negative) |
| balance_check_ok | bool NULL | null if not checkable |
| counterparty_key | str(200) NULL | normalised counterparty computed by code (M06 §bank) |
| rule_tags | JSONB NOT NULL default '[]' | deterministic tags e.g. `["BOUNCE_PATTERN","NACH"]` |
Indexes: (submission_id, txn_date), (counterparty_key).

### 2.8 `transaction_classifications` (M07)
| Column | Type | Notes |
|---|---|---|
| id | uuid PK | |
| analysis_run_id | uuid FK | |
| transaction_id | uuid FK bank_transactions | UNIQUE(analysis_run_id, transaction_id) |
| category | str(30) NOT NULL | `TxnCategory` |
| confidence | NUMERIC(4,3) NOT NULL | |
| method | str(10) NOT NULL | `RULE` or `LLM` or `NONE` |
| prompt_version | str(20) NULL | |

### 2.9 Document-specific extraction tables (M06)
**`gst_filings`**: id, document_id FK, gstin str(15), return_type str(10), period str(7) `YYYY-MM`, taxable_turnover money, total_tax money NULL, filing_date date NULL, page_number int. UNIQUE(document_id, return_type, period).

**`itr_filings`**: id, document_id FK, pan str(10), assessment_year str(9) `2026-27`, form_type str(10), gross_turnover money NULL, business_income money NULL, gross_total_income money NULL, total_income money NULL, tax_paid money NULL, filing_date date NULL, page_number int.

**`financial_statements`**: id, document_id FK, fiscal_year str(9), revenue money NULL, other_income money NULL, total_expenses money NULL, depreciation money NULL, finance_cost money NULL, profit_before_tax money NULL, profit_after_tax money NULL, total_debt money NULL, net_worth money NULL, current_assets money NULL, current_liabilities money NULL, auditor_opinion str(15), field_pages JSONB (field → page number).

**`bureau_accounts`**: id, document_id FK, lender_name str(200), account_type str(100), ownership str(50) NULL, sanctioned_amount money NULL, current_balance money NULL, emi_amount money NULL, max_dpd_12m int NULL, status str(15), opened_on date NULL, page_number int. (Bureau score and enquiry counts go in `documents.extraction_summary`.)

**`kyc_identities`**: id, document_id FK, id_type str(10), id_value str(50), name_on_document str(300) NULL, page_number int.

**`existing_loans`**: id, document_id FK, lender_name str(200), loan_type str(100) NULL, outstanding money NULL, emi_amount money NULL, remaining_tenure_months int NULL, page_number int.

### 2.10 `analysis_runs` (M12)
| Column | Type | Notes |
|---|---|---|
| id | uuid PK | |
| application_id | uuid FK | |
| submission_id | uuid FK | |
| thread_id | str(64) NOT NULL UNIQUE | LangGraph thread |
| status | str(20) NOT NULL | `AnalysisRunStatus` |
| policy_profile_id | uuid FK policy_profiles | exact version used |
| prompt_versions | JSONB NOT NULL | `{"classifier": "v1.0.0", "review": "v1.0.0", "memo": "v1.0.0", "splitter": "v1.0.0", "column_mapper": "v1.0.0"}` |
| llm_provider, llm_model | str(50), str(100) NULL | null in mock mode |
| risk_tier | int NULL | 1–4 |
| tier_reasons | JSONB NULL | list of `{rule_id, finding_code, tier}` |
| failure_message | text NULL | |
| started_at | ts NOT NULL | |
| awaiting_decision_at, completed_at | ts NULL | |
Constraint: at most one run per application with status in (`RUNNING`, `AWAITING_DECISION`) — partial unique index.

### 2.11 `analysis_metrics` (M08)
| Column | Type | Notes |
|---|---|---|
| id | uuid PK | |
| analysis_run_id | uuid FK | |
| metric_key | str(80) NOT NULL | catalogue in M08 §4 |
| period | str(7) NULL | `YYYY-MM` for monthly series, NULL for aggregates |
| value | NUMERIC(20,6) NULL | NULL = not computable |
| unit | str(10) NOT NULL | `MetricUnit` |
| details | JSONB NOT NULL default '{}' | inputs used, transaction ids, reason if NULL |
UNIQUE(analysis_run_id, metric_key, period) — use `COALESCE(period,'')` in the unique index.

### 2.12 `findings` (M09/M10)
| Column | Type | Notes |
|---|---|---|
| id | uuid PK | |
| analysis_run_id | uuid FK | |
| code | str(80) NOT NULL | `FND_*` catalogue in M09 §5 / M10 |
| category | str(40) NOT NULL | `DECLARED_VS_PROVEN`, `CROSS_DOCUMENT`, `BANKING_BEHAVIOUR`, `IDENTITY`, `COMPLETENESS`, `POLICY_LIMIT`, `QUALITATIVE`, `SYSTEM` |
| severity | str(10) NOT NULL | `Severity` (initial; policy may escalate) |
| source | str(10) NOT NULL | `FindingSource` |
| title | str(200) NOT NULL | neutral language (R-15) |
| description | text NOT NULL | |
| citations | JSONB NOT NULL | list of `Citation` (§5); at least one (R-10) except `SYSTEM` findings |
| values | JSONB NOT NULL default '{}' | strings: `declared`, `observed`, `difference`, `difference_pct`, `tolerance` |
| policy_rule_id | str(80) NULL | rule that set severity/tier |
| confidence | NUMERIC(4,3) NULL | AI findings only |
| created_at | ts NOT NULL | |

### 2.13 `decisions` (M13)
| Column | Type | Notes |
|---|---|---|
| id | uuid PK | |
| application_id | uuid FK | |
| analysis_run_id | uuid FK UNIQUE | one decision per run |
| decision | str(10) NOT NULL | `DecisionType` |
| comments | text NULL | max 2000 chars; **required** when tier >= policy `comments_required_from_tier` |
| reviewer_id | uuid FK reviewers | |
| decided_at | ts NOT NULL | |
| resulting_status | str(30) NOT NULL | `REFERRED_FOR_SANCTION` or `REJECTED` |

### 2.14 `credit_memos` (M13)
id, application_id FK, analysis_run_id FK, decision_id FK NULL (draft memos have none), version int, content_markdown text, content_hash str(64), prompt_version str(20) NULL, generated_at ts. UNIQUE(analysis_run_id, version).

### 2.15 `audit_events` (M14) — append-only
| Column | Type | Notes |
|---|---|---|
| seq | BIGINT PK | global chain order, **assigned by the insert trigger** under an advisory lock (not BIGSERIAL — see M14 §3.2) |
| event_id | uuid NOT NULL UNIQUE | |
| event_type | str(40) NOT NULL | `AuditEventType` |
| application_id | uuid NULL | indexed |
| analysis_run_id | uuid NULL | |
| actor_type | str(10) NOT NULL | `ActorType` |
| actor_id | str(100) NOT NULL | reviewer uuid or `system:<component>` |
| payload | JSONB NOT NULL | strings/ints/bools/lists/objects only — **no floats** |
| payload_hash | str(64) NOT NULL | SHA-256 of canonical JSON (computed in Python) |
| prev_hash | str(64) NOT NULL | set by trigger |
| self_hash | str(64) NOT NULL | set by trigger |
| occurred_at | ts NOT NULL | set by app (UTC, ISO-8601 with microseconds) |
Triggers: `BEFORE INSERT` computes hashes (M14 §3); `BEFORE UPDATE OR DELETE` raises an exception.

## 3. State machines (authoritative)

### 3.1 Application
| From | To | Trigger | Who |
|---|---|---|---|
| — | DRAFT | `POST /applications` | INTAKE/ADMIN |
| DRAFT | SUBMITTED | first submission marked complete | INTAKE/ADMIN |
| SUBMITTED | PROCESSING | ingestion task starts | system |
| PROCESSING | IN_REVIEW | analysis run reaches human gate | system |
| PROCESSING / IN_REVIEW | PROCESSING | new submission completed (old run SUPERSEDED, D-014) | INTAKE/ADMIN |
| SUBMITTED / PROCESSING | FAILED | ingestion or analysis infrastructure failure after retries | system |
| FAILED | PROCESSING | `POST /applications/{id}/retry` or new submission | ADMIN/INTAKE |
| IN_REVIEW | REFERRED_FOR_SANCTION | decision APPROVED | UNDERWRITER |
| IN_REVIEW | REJECTED | decision REJECTED | UNDERWRITER |
`REFERRED_FOR_SANCTION` and `REJECTED` are terminal and immutable. Any other transition is an error `ERR_INVALID_STATE`.

### 3.2 Submission
`PENDING_UPLOAD → RECEIVED → PROCESSING → PROCESSED | FAILED`. Any non-terminal or `PROCESSED` submission becomes `SUPERSEDED` when a newer submission of the same application is completed. A presigned upload not completed within `PRESIGNED_URL_EXPIRY_SECONDS` stays `PENDING_UPLOAD` and is ignored.

### 3.3 Analysis run
`RUNNING → AWAITING_DECISION → COMPLETED`; `RUNNING → FAILED` (infrastructure only); `RUNNING | AWAITING_DECISION → SUPERSEDED`.

## 4. Audit event types
| Event | Emitted when | Payload (keys) |
|---|---|---|
| `APPLICATION_CREATED` | application created | `application_id, policy_profile_key, declared` (all declared figures as strings) |
| `APPLICATION_UPDATED` | declared figures/metadata changed via PATCH (DRAFT only); not emitted for a no-op patch | `application_id, changes` = `{field: {from, to}}` with money at 2 dp and rate at 6 dp (D-036) |
| `SUBMISSION_RECEIVED` | upload completed & validated | `submission_id, version_no, set_checksum, files` (list of `{file_id, file_index, content_type, declared_doc_type, file_checksum, page_count}`), `carried_forward_from` |
| `SUBMISSION_PROCESSED` | split + extraction done | `submission_id, manifest` (doc types + page ranges), `extraction_status_by_document` |
| `SUBMISSION_FAILED` | ingestion failed | `submission_id, failure_code` |
| `SUBMISSION_SUPERSEDED` | newer submission completed | `submission_id, superseded_by` |
| `ANALYSIS_STARTED` | run created | `analysis_run_id, submission_id, set_checksum, policy_profile_key, policy_version, policy_content_hash, prompt_versions, llm_provider, llm_model` |
| `ANALYSIS_COMPLETED` | run reaches human gate | `analysis_run_id, risk_tier, tier_reasons, findings_digest` (SHA-256 of canonical JSON of all findings), `metrics_digest` |
| `ANALYSIS_FAILED` | run failed | `analysis_run_id, failure_message` |
| `ANALYSIS_SUPERSEDED` | run superseded | `analysis_run_id, superseded_by_submission_id` |
| `DECISION_RECORDED` | underwriter decided | `analysis_run_id, decision, resulting_status, reviewer_id, comments_hash, memo_hash, findings_digest, set_checksum` |
| `REVIEWER_CREATED` / `REVIEWER_DEACTIVATED` / `API_KEY_ROTATED` | admin actions | `reviewer_id, role` (never the key) |
| `POLICY_PROFILE_LOADED` | new profile version loaded at startup | `profile_key, version, content_hash` |

## 5. Shared JSON shapes
**Citation**
```json
{ "document_id": "uuid", "page_number": 7, "transaction_id": "uuid|null", "field": "gross_turnover|null", "quote": "short excerpt <= 200 chars|null" }
```
**Finding values** (all strings to avoid float issues)
```json
{ "declared": "500000.00", "observed": "312450.75", "difference": "187549.25", "difference_pct": "37.51", "tolerance": "15.00" }
```

## 6. Migration from legacy
1. P0-07 creates Alembic baseline matching the current legacy schema (no changes), then new revisions add the target tables.
2. Legacy endpoints keep working until Phase 1 replaces them (P1-14 removes legacy routes after user approval).
3. Legacy tables are never dropped without explicit user approval (R-19, D-023).
