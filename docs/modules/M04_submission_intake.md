# M04 — Submission Intake & Storage

| Status | Phase | Code |
|---|---|---|
| PARTIAL (legacy single-document upload exists) | 1 (P1-05 PDFs, both modes; P1-15 images) | `app/api/routers/submissions.py`, `app/services/submission_service.py`, `app/tasks/ingestion.py`, `app/core/storage.py`, `app/repositories/submissions_repo.py` |

## 1. Purpose
Receive the borrower's documents safely in either of the two ways (D-031) — **one combined PDF** or **one labelled file per document** (PDF or image), or a mix — keep every version (D-013), validate each file, and run the ingestion pipeline (page text → split/verify → extract) before handing over to the analysis workflow.

## 2. Responsibilities
- Open submissions, add/remove files (presigned uploads; dev-only direct upload), complete.
- Carry forward files from a previous submission (add one missing document without re-uploading the rest).
- Submission versioning and superseding (D-013, D-014).
- Ingestion Celery task: download, validate per file, checksum, page numbering, call M05 (page text incl. vision, split/verify) and M06, persist, audit, enqueue analysis (M12).
- Temp file hygiene on the worker.

Out of scope: page classification and vision transcription logic (M05), extraction (M06), analysis (M12).

## 3. Current implementation (legacy)
`document_service.py` + `worker.py::process_document_task`: one PDF per "document", key `{borrower_id}/{doc_id}.pdf`, 20 MB limit, magic bytes check, SHA-256, `parse_financial_evidence`, status strings on `document_evidence`. Local upload saves to `uploads/{doc_id}.pdf`. See CURRENT_STATE §4.

## 4. Target design
### 4.1 Upload flow (API_SPEC §2.3)
1. **Open** — `POST /applications/{id}/submissions {carry_forward_from_submission_id?}`:
   - Application not terminal; no other open submission (lock application `FOR UPDATE`).
   - `version_no = max+1`; insert submission `PENDING_UPLOAD`.
   - If carrying forward: copy each `VALID` file row of the source submission (same `storage_key`, `file_checksum`, `content_type`, `declared_doc_type`; `carried_from_file_id` set; status `UPLOADED` — re-validated during ingestion).
2. **Add files** — `POST …/files/presigned-url {original_filename, content_type, declared_doc_type?}` (repeat):
   - Check content type ∈ {pdf, jpeg, png}, file count ≤ `MAX_FILES_PER_SUBMISSION`, `declared_doc_type` ∈ `DocumentType` minus {UNKNOWN}.
   - Insert `submission_files` row `PENDING_UPLOAD`, next `file_index`, key `submissions/{application_id}/files/{file_id}.{ext}`.
   - Presigned POST with conditions `content-length-range` (1…`MAX_FILE_BYTES`) and exact `Content-Type`.
   - `DELETE …/files/{file_id}` unlinks a file while open (storage untouched).
3. **Complete** — `POST …/complete`:
   - Idempotent if already `RECEIVED` or later.
   - ≥ 1 file → else `ERR_NO_FILES`; `head_object` every non-carried file → missing ones → `ERR_UPLOAD_NOT_FOUND` (list ids); set `file_size_bytes`, file status `UPLOADED`.
   - Mark submission `RECEIVED`; supersede older non-final submissions and any `RUNNING`/`AWAITING_DECISION` run (audit `SUBMISSION_SUPERSEDED`, `ANALYSIS_SUPERSEDED`) — D-014.
   - Application: DRAFT→SUBMITTED, or IN_REVIEW/PROCESSING/FAILED→PROCESSING (M03 `transition`).
   - Enqueue `loanlens.ingestion.process_submission(submission_id)`.
4. **Dev** — `POST …/files/upload` (multipart) when `ENABLE_LOCAL_UPLOAD=true`: streams to storage via `put_object` (not local disk, so any worker can read it) and marks the file `UPLOADED`.

### 4.2 Ingestion task `loanlens.ingestion.process_submission(submission_id)`
```
1. Load submission; if status ∉ {RECEIVED, PROCESSING} → exit (idempotency / superseded).
2. Mark PROCESSING.
3. For each file in file_index order (download to WORKER_TEMP_DIR/{file_id}.{ext}):
   a. Validate (first failure wins; failure → file INVALID with failure_code, continue with next file):
      - bytes match content type: PDF "%PDF-"; JPEG FF D8 FF; PNG 89 50 4E 47 → else ERR_FILE_INVALID
      - size <= MAX_FILE_BYTES → ERR_FILE_TOO_LARGE
      - PDF: opens with pdfplumber, not encrypted → ERR_FILE_ENCRYPTED; pages <= MAX_FILE_PAGES → ERR_FILE_TOO_MANY_PAGES
      - Image: opens with Pillow; shorter side >= IMAGE_MIN_SIDE_PX (800) → ERR_IMAGE_TOO_SMALL
   b. SHA-256 checksum (streamed, 1 MB blocks), page_count (image = 1), first_page_number = running total + 1.
   c. Mark VALID.
4. If no VALID file → submission FAILED (ERR_NO_VALID_FILES). If total pages > MAX_SUBMISSION_PAGES → FAILED (ERR_SUBMISSION_TOO_MANY_PAGES).
5. set_checksum = sha256("\n".join(file checksums in file_index order of VALID files)); page_count; audit SUBMISSION_RECEIVED.
6. M05 read_pages(files) → page text for every page (PDF text layer, or LLM vision for images and image-only
   PDF pages); then M05 split_and_verify(...) → pages, documents (with declared/verified type), manifest. Persist.
   - If not a single page has readable text → FAILED (ERR_NO_READABLE_TEXT).
7. For each document: M06 extract(document) → persist rows. Per-document failures do NOT fail the
   submission (extraction_status FAILED/PARTIAL → findings in M09).
8. Mark PROCESSED; audit SUBMISSION_PROCESSED (manifest + extraction statuses + invalid files).
9. Enqueue loanlens.workflow.run_analysis(submission_id).
10. finally: delete temp files.
Unexpected exception → Celery autoretry (3×, backoff 30 s / 2 min / 5 min); then FAILED with
ERR_EXTRACTION_INTERNAL. Submission FAILED → application FAILED + audit SUBMISSION_FAILED.
```
- Idempotency: page/document/row inserts are upserts on their unique keys; a re-run produces identical rows. Vision transcriptions already stored for a page (same file checksum + page) are reused, not re-requested (saves cost).
- Before steps 3, 6, 7, 8 the task re-reads the submission status and stops quietly if it became `SUPERSEDED`.

### 4.3 Storage module (`app/core/storage.py`)
Keep the legacy functions, plus `head_object(key) -> int | None`, `put_object(key, fileobj, content_type)`, `download_to(key, path)`. Build the boto3 client lazily (legacy builds it at import). Application code never deletes objects (R-19).

## 5. Configuration
`MAX_FILE_BYTES` (25 MB), `MAX_FILE_PAGES` (300), `MAX_FILES_PER_SUBMISSION` (50), `MAX_SUBMISSION_PAGES` (400), `IMAGE_MIN_SIDE_PX` (800), `PRESIGNED_URL_EXPIRY_SECONDS` (3600), `ENABLE_LOCAL_UPLOAD` (false), `WORKER_TEMP_DIR` (`uploads/`), S3 settings (M01). New dependency for images: **Pillow** (add in P1-15, R-22).

## 6. Edge cases
- Same file uploaded twice in one submission (same checksum) → second marked VALID but M05 dedupes documents with identical checksums and raises `FND_DOC_DUPLICATE_FILE` (LOW).
- A labelled file actually contains several document types (e.g. labelled BANK_STATEMENT but has a GST page) → M05 splits inside the file and flags `FND_DOC_TYPE_MISMATCH` for the extra part.
- New submission completes while the previous one is ingesting → the old task stops at its next status check.
- Presigned URL never used → file stays `PENDING_UPLOAD`; complete fails with `ERR_UPLOAD_NOT_FOUND` until it is deleted or uploaded.
- Application decided while a submission is open → complete returns `ERR_APPLICATION_IMMUTABLE`.
- Some invalid files, some valid → processing continues; each invalid file becomes a `FND_DOC_FILE_INVALID` finding.

## 7. Tests and acceptance
P1-05 (PDFs): combined-only, one-by-one-only and mixed submissions on M16 PDFs; carry-forward + add one document; delete file while open; each file validation code; supersede logic; idempotent re-run; temp files removed.
P1-15 (images): JPEG/PNG validation, image-too-small, image page numbering and transcription reuse on re-run.

## 8. Dependencies
M01, M02, M03 (transition), M05, M06, M12 (enqueue), M14 (audit).
