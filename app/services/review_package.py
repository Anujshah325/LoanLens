"""
app/services/review_package.py
------------------------------
Underwriter review read models and Review Package builder (M13 §4.1, API_SPEC §2.4).
Supports ?analysis_run_id= run switching across current and historic runs.
"""

import uuid
from collections import Counter
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ForbiddenError, NotFoundError, ValidationFailedError
from app.domain.enums import DocumentType, MetricUnit, ReviewerRole
from app.engine.policy import PolicyProfileSpec
from app.repositories.analysis_repo import (
    AnalysisMetric,
    AnalysisRun,
    Finding,
    list_findings_for_run,
    list_metrics_for_run,
    list_runs_for_application,
)
from app.repositories.applications_repo import LoanApplication, get_application_by_id
from app.repositories.decisions_repo import CreditMemo, Decision, get_latest_memo_for_run
from app.repositories.documents_repo import (
    get_submission_page,
    list_documents_for_submission,
    list_pages_for_submission,
)
from app.repositories.policies_repo import PolicyProfile
from app.repositories.reviewers_repo import Reviewer
from app.repositories.submissions_repo import (
    Submission,
    get_submission_by_id,
    list_files_for_submission,
    list_submissions_for_application,
)
from app.repositories.transactions_repo import (
    BankTransaction,
    TransactionClassification,
    list_classified_transactions_page,
)
from app.services.application_service import get_application_view
from app.services.memo import MemoContext, persist_credit_memo, render_credit_memo_markdown
from app.services.policy_service import get_profile_by_id
from app.services.reconciliation_service import _NOT_PRESENT

REVIEW_KEY_METRICS: tuple[str, ...] = (
    "window_months",
    "verified_monthly_revenue",
    "verified_monthly_revenue_median",
    "revenue_volatility_ratio",
    "non_operating_credit_ratio",
    "cash_deposit_ratio",
    "unclassified_credit_ratio",
    "revenue_trend_ratio",
    "detected_emi_total",
    "detected_emi_count",
    "declared_emi_total",
    "bureau_emi_total",
    "existing_emi_total_used",
    "proposed_emi",
    "foir_ratio",
    "bounce_count",
    "bounce_charge_count",
    "average_daily_balance",
    "minimum_balance",
    "negative_balance_days",
    "average_balance_to_emi_ratio",
    "round_trip_count",
    "round_trip_amount",
    "top_customer_concentration_ratio",
    "balance_check_ok_ratio",
    "gst_turnover_window_total",
    "gst_to_bank_ratio",
    "gst_filing_gap_count",
    "gst_late_filing_count",
    "itr_latest_turnover",
    "itr_latest_total_income",
    "itr_to_gst_annual_ratio",
    "declared_vs_gst_annual_ratio",
    "dscr",
    "financials_to_gst_revenue_ratio",
    "leverage_ratio",
    "current_ratio",
    "bureau_max_dpd_12m",
    "bureau_active_accounts",
    "bureau_enquiries_6m",
)

_SEVERITY_ORDER: dict[str, int] = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "LOW": 3}
_WHOLE_UNITS = frozenset({str(MetricUnit.COUNT), str(MetricUnit.MONTHS), str(MetricUnit.DAYS)})


def _ensure_review_reader(reviewer: Reviewer) -> None:
    if reviewer.role not in {str(ReviewerRole.UNDERWRITER), str(ReviewerRole.ADMIN)}:
        raise ForbiddenError("Only UNDERWRITER or ADMIN roles may inspect review data.")


def _format_metric_str(val: Decimal | None, unit: str) -> str | None:
    if val is None:
        return None
    if unit == str(MetricUnit.INR):
        return f"{val.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP):.2f}"
    if unit in _WHOLE_UNITS:
        return str(int(val.quantize(Decimal("1"), rounding=ROUND_HALF_UP)))
    return f"{val.quantize(Decimal('0.000001'), rounding=ROUND_HALF_UP):.6f}"


def _format_summary_metric(metric: AnalysisMetric) -> str | int | None:
    if metric.value is None:
        return None
    if metric.unit in _WHOLE_UNITS:
        return int(metric.value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return _format_metric_str(metric.value, metric.unit)


def sort_findings(findings: list[Finding]) -> list[Finding]:
    """Order findings strictly CRITICAL -> HIGH -> MEDIUM -> LOW, then chronological."""
    return sorted(
        findings,
        key=lambda f: (_SEVERITY_ORDER.get(f.severity, 99), f.created_at, str(f.id)),
    )


def _serialize_finding(finding: Finding) -> dict[str, Any]:
    return {
        "id": str(finding.id),
        "analysis_run_id": str(finding.analysis_run_id),
        "code": finding.code,
        "category": finding.category,
        "severity": finding.severity,
        "source": finding.source,
        "title": finding.title,
        "description": finding.description,
        "citations": finding.citations or [],
        "values": finding.values or {},
        "policy_rule_id": finding.policy_rule_id,
        "confidence": f"{finding.confidence:.3f}" if finding.confidence is not None else None,
        "created_at": finding.created_at.isoformat(),
    }


def _serialize_run_info(run: AnalysisRun, profile: PolicyProfile) -> dict[str, Any]:
    return {
        "id": str(run.id),
        "status": run.status,
        "policy_profile_key": profile.profile_key,
        "policy_version": profile.version,
        "prompt_versions": run.prompt_versions or {},
        "llm_provider": run.llm_provider,
        "llm_model": run.llm_model,
        "risk_tier": run.risk_tier,
        "started_at": run.started_at.isoformat(),
        "awaiting_decision_at": (
            run.awaiting_decision_at.isoformat() if run.awaiting_decision_at else None
        ),
        "completed_at": run.completed_at.isoformat() if run.completed_at else None,
    }


async def _resolve_run_context(
    db: AsyncSession,
    *,
    application_id: uuid.UUID,
    reviewer: Reviewer,
    analysis_run_id: uuid.UUID | None = None,
) -> tuple[
    LoanApplication,
    AnalysisRun,
    list[AnalysisRun],
    Submission | None,
    PolicyProfile,
    PolicyProfileSpec,
]:
    _ensure_review_reader(reviewer)
    app_row = await get_application_by_id(db, application_id)
    if app_row is None:
        raise NotFoundError(
            f"Application '{application_id}' not found.",
            details={"application_id": str(application_id)},
        )

    runs = await list_runs_for_application(db, application_id)
    if not runs:
        raise NotFoundError(
            "No analysis run found for this application.",
            details={"application_id": str(application_id)},
        )

    selected: AnalysisRun | None = None
    if analysis_run_id is not None:
        selected = next((r for r in runs if r.id == analysis_run_id), None)
        if selected is None:
            raise NotFoundError(
                f"Analysis run '{analysis_run_id}' not found for this application.",
                details={
                    "application_id": str(application_id),
                    "analysis_run_id": str(analysis_run_id),
                },
            )
    else:
        subs = await list_submissions_for_application(db, application_id)
        latest_sub = subs[0] if subs else None
        if latest_sub is not None:
            selected = next((r for r in runs if r.submission_id == latest_sub.id), None)
        if selected is None:
            selected = runs[0]

    submission = await get_submission_by_id(db, selected.submission_id)
    profile_row, profile_spec = await get_profile_by_id(db, selected.policy_profile_id)
    return app_row, selected, runs, submission, profile_row, profile_spec


async def build_manifest_view(
    db: AsyncSession,
    *,
    submission_id: uuid.UUID,
    spec: PolicyProfileSpec | None,
) -> dict[str, Any]:
    """Assemble submission document manifest (documents, missing required, unknown, image-only)."""
    docs = await list_documents_for_submission(db, submission_id)
    pages = await list_pages_for_submission(db, submission_id)
    files = await list_files_for_submission(db, submission_id)

    files_by_id = {f.id: f for f in files}
    docs_per_file = Counter(d.file_id for d in docs)
    doc_type_by_id = {d.id: d.doc_type for d in docs}

    entries: list[dict[str, Any]] = []
    for doc in docs:
        file_row = files_by_id.get(doc.file_id)
        mismatch: str | None = None
        if doc.type_verified is False:
            mismatch = "WHOLE_FILE" if docs_per_file[doc.file_id] == 1 else "EXTRA_DOCUMENT"
        entries.append(
            {
                "document_id": str(doc.id),
                "file_id": str(doc.file_id),
                "source_filename": file_row.original_filename if file_row else None,
                "doc_type": doc.doc_type,
                "declared_doc_type": doc.declared_doc_type,
                "type_verified": doc.type_verified,
                "mismatch": mismatch,
                "page_start": doc.page_start,
                "page_end": doc.page_end,
                "confidence": f"{doc.confidence:.3f}",
                "text_method": doc.text_method,
                "extraction_status": doc.extraction_status,
                "summary": doc.extraction_summary or {},
            }
        )

    present = {DocumentType(d.doc_type) for d in docs} - _NOT_PRESENT
    missing_required: list[str] = []
    if spec is not None:
        missing_required = [
            str(req.type) for req in spec.required_documents if req.type not in present
        ]

    unknown_pages = sorted(
        p.page_number
        for p in pages
        if p.detected_type == str(DocumentType.UNKNOWN)
        or (
            p.document_id is not None
            and doc_type_by_id.get(p.document_id) == str(DocumentType.UNKNOWN)
        )
    )
    image_only_pages = sorted(
        p.page_number
        for p in pages
        if not p.has_text_layer and (p.signals or {}).get("reason") != "duplicate_file"
    )
    dup_file_ids = {p.file_id for p in pages if (p.signals or {}).get("reason") == "duplicate_file"}
    duplicate_files = [
        {
            "file_id": str(fid),
            "original_filename": files_by_id[fid].original_filename if fid in files_by_id else None,
        }
        for fid in sorted(dup_file_ids, key=str)
    ]

    return {
        "entries": entries,
        "missing_required_documents": missing_required,
        "unknown_page_numbers": unknown_pages,
        "image_only_page_numbers": image_only_pages,
        "duplicate_files": duplicate_files,
    }


async def get_manifest_payload(
    db: AsyncSession,
    *,
    application_id: uuid.UUID,
    reviewer: Reviewer,
    analysis_run_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    _, run, _, _, _, spec = await _resolve_run_context(
        db, application_id=application_id, reviewer=reviewer, analysis_run_id=analysis_run_id
    )
    return await build_manifest_view(db, submission_id=run.submission_id, spec=spec)


async def get_metrics_payload(
    db: AsyncSession,
    *,
    application_id: uuid.UUID,
    reviewer: Reviewer,
    analysis_run_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    _, run, _, _, _, _ = await _resolve_run_context(
        db, application_id=application_id, reviewer=reviewer, analysis_run_id=analysis_run_id
    )
    rows = await list_metrics_for_run(db, run.id)
    return {
        "analysis_run_id": str(run.id),
        "metrics": [
            {
                "metric_key": m.metric_key,
                "period": m.period,
                "value": _format_metric_str(m.value, m.unit),
                "unit": m.unit,
                "details": m.details or {},
            }
            for m in rows
        ],
    }


async def get_findings_payload(
    db: AsyncSession,
    *,
    application_id: uuid.UUID,
    reviewer: Reviewer,
    analysis_run_id: uuid.UUID | None = None,
    severity: str | None = None,
    source: str | None = None,
) -> dict[str, Any]:
    _, run, _, _, _, _ = await _resolve_run_context(
        db, application_id=application_id, reviewer=reviewer, analysis_run_id=analysis_run_id
    )
    rows = await list_findings_for_run(db, run.id, severity=severity, source=source)
    return {"items": [_serialize_finding(f) for f in sort_findings(rows)]}


_PG_INT_MAX = 2_147_483_647  # Postgres INTEGER; larger values would fail as a 500


def _parse_txn_cursor(cursor: str | None) -> tuple[date | None, int | None]:
    if not cursor:
        return None, None
    try:
        date_str, row_str = cursor.split("|", 1)
        row = int(row_str)
        if not 0 <= row <= _PG_INT_MAX:
            raise ValueError("row index out of range")
        return date.fromisoformat(date_str), row
    except ValueError as exc:
        raise ValidationFailedError("Invalid transaction pagination cursor.") from exc


def _serialize_transaction(
    txn: BankTransaction, classification: TransactionClassification | None
) -> dict[str, Any]:
    return {
        "id": str(txn.id),
        "document_id": str(txn.document_id),
        "submission_id": str(txn.submission_id),
        "row_index": txn.row_index,
        "page_number": txn.page_number,
        "txn_date": txn.txn_date.isoformat(),
        "value_date": txn.value_date.isoformat() if txn.value_date else None,
        "narration": txn.narration,
        "reference": txn.reference,
        "direction": txn.direction,
        "amount": f"{txn.amount:.2f}",
        "balance": f"{txn.balance:.2f}" if txn.balance is not None else None,
        "balance_check_ok": txn.balance_check_ok,
        "counterparty_key": txn.counterparty_key,
        "rule_tags": txn.rule_tags or [],
        "category": classification.category if classification else "UNCLASSIFIED",
        "confidence": (f"{classification.confidence:.3f}" if classification is not None else None),
        "method": classification.method if classification else "NONE",
    }


async def get_transactions_payload(
    db: AsyncSession,
    *,
    application_id: uuid.UUID,
    reviewer: Reviewer,
    analysis_run_id: uuid.UUID | None = None,
    category: str | None = None,
    direction: str | None = None,
    from_date: date | None = None,
    to_date: date | None = None,
    limit: int = 50,
    cursor: str | None = None,
) -> dict[str, Any]:
    _, run, _, _, _, _ = await _resolve_run_context(
        db, application_id=application_id, reviewer=reviewer, analysis_run_id=analysis_run_id
    )
    c_date, c_row = _parse_txn_cursor(cursor)
    rows = await list_classified_transactions_page(
        db,
        submission_id=run.submission_id,
        analysis_run_id=run.id,
        category=category,
        direction=direction,
        from_date=from_date,
        to_date=to_date,
        limit=limit + 1,
        cursor_txn_date=c_date,
        cursor_row_index=c_row,
    )
    next_cursor: str | None = None
    if len(rows) > limit:
        rows = rows[:limit]
        last_txn, _ = rows[-1]
        next_cursor = f"{last_txn.txn_date.isoformat()}|{last_txn.row_index}"
    return {
        "items": [_serialize_transaction(t, c) for t, c in rows],
        "next_cursor": next_cursor,
    }


async def get_page_evidence_payload(
    db: AsyncSession,
    *,
    application_id: uuid.UUID,
    reviewer: Reviewer,
    page_number: int,
    analysis_run_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    if page_number < 1:
        raise NotFoundError(
            f"Page {page_number} not found in this submission.",
            details={"page_number": page_number},
        )
    _, run, _, _, _, _ = await _resolve_run_context(
        db, application_id=application_id, reviewer=reviewer, analysis_run_id=analysis_run_id
    )
    page = await get_submission_page(db, run.submission_id, page_number)
    if page is None:
        raise NotFoundError(
            f"Page {page_number} not found in this submission.",
            details={"page_number": page_number, "submission_id": str(run.submission_id)},
        )
    files = await list_files_for_submission(db, run.submission_id)
    file_row = next((f for f in files if f.id == page.file_id), None)
    return {
        "submission_id": str(page.submission_id),
        "page_number": page.page_number,
        "file_id": str(page.file_id),
        "source_filename": file_row.original_filename if file_row else None,
        "page_in_file": page.page_in_file,
        "page_text": page.page_text,
        "text_method": page.text_method,
        "vision_confidence": (
            f"{page.vision_confidence:.3f}" if page.vision_confidence is not None else None
        ),
        "detected_type": page.detected_type,
        "confidence": f"{page.confidence:.3f}",
        "method": page.method,
    }


async def get_memo_payload(
    db: AsyncSession,
    *,
    application_id: uuid.UUID,
    reviewer: Reviewer,
    analysis_run_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    _, run, _, _, _, _ = await _resolve_run_context(
        db, application_id=application_id, reviewer=reviewer, analysis_run_id=analysis_run_id
    )
    memo = await get_latest_memo_for_run(db, run.id)
    if memo is None:
        raise NotFoundError(
            "Credit memo not found for this analysis run.",
            details={"analysis_run_id": str(run.id)},
        )
    return {
        "id": str(memo.id),
        "application_id": str(memo.application_id),
        "analysis_run_id": str(memo.analysis_run_id),
        "decision_id": str(memo.decision_id) if memo.decision_id else None,
        "version": memo.version,
        "content_markdown": memo.content_markdown,
        "content_hash": memo.content_hash,
        "prompt_version": memo.prompt_version,
        "generated_at": memo.generated_at.isoformat(),
    }


async def get_review_package_payload(
    db: AsyncSession,
    *,
    application_id: uuid.UUID,
    reviewer: Reviewer,
    analysis_run_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    """Assemble full M13 §4.1 Review Package for `/applications/{id}/review`."""
    app_row, run, all_runs, submission, profile_row, spec = await _resolve_run_context(
        db, application_id=application_id, reviewer=reviewer, analysis_run_id=analysis_run_id
    )
    app_view = await get_application_view(db, application_id=app_row.id, reviewer=reviewer)

    metrics = await list_metrics_for_run(db, run.id)
    findings = sort_findings(await list_findings_for_run(db, run.id))
    manifest = await build_manifest_view(db, submission_id=run.submission_id, spec=spec)

    aggregate_by_key = {m.metric_key: m for m in metrics if m.period is None}
    key_metrics: dict[str, str | int | None] = {
        "declared_monthly_revenue": f"{app_row.declared_monthly_revenue:.2f}",
    }
    for key in REVIEW_KEY_METRICS:
        if key in aggregate_by_key:
            key_metrics[key] = _format_summary_metric(aggregate_by_key[key])

    comments_required = (
        run.risk_tier is not None and run.risk_tier >= spec.review.comments_required_from_tier
    )

    stored_memo = await get_latest_memo_for_run(db, run.id)
    if stored_memo is not None:
        memo_markdown = stored_memo.content_markdown
    else:
        memo_markdown = render_credit_memo_markdown(
            MemoContext(
                application=app_row,
                analysis_run=run,
                policy_profile=profile_row,
                submission=submission,
                metrics=metrics,
                findings=findings,
                manifest_entries=manifest["entries"],
                missing_required_documents=manifest["missing_required_documents"],
                unknown_page_numbers=manifest["unknown_page_numbers"],
                image_only_page_numbers=manifest["image_only_page_numbers"],
            )
        )

    profile_cache: dict[uuid.UUID, PolicyProfile] = {profile_row.id: profile_row}
    available_runs: list[dict[str, Any]] = []
    for item in all_runs:
        prof = profile_cache.get(item.policy_profile_id)
        if prof is None:
            prof, _ = await get_profile_by_id(db, item.policy_profile_id)
            profile_cache[item.policy_profile_id] = prof
        available_runs.append(_serialize_run_info(item, prof))

    return {
        "application": app_view.model_dump(mode="json"),
        "analysis_run": _serialize_run_info(run, profile_row),
        "available_runs": available_runs,
        "risk_tier": run.risk_tier,
        "tier_reasons": run.tier_reasons or [],
        "comments_required": comments_required,
        "manifest": manifest,
        "key_metrics": key_metrics,
        "findings": [_serialize_finding(f) for f in findings],
        "memo_draft_markdown": memo_markdown,
    }


async def generate_and_save_run_memo(
    db: AsyncSession,
    *,
    application: LoanApplication,
    run: AnalysisRun,
    decision: Decision | None = None,
    decider: Reviewer | None = None,
) -> CreditMemo:
    """Assemble persisted run data and store a Draft (decision=None) or Final CreditMemo."""
    profile_row, spec = await get_profile_by_id(db, run.policy_profile_id)
    submission = await get_submission_by_id(db, run.submission_id)
    metrics = await list_metrics_for_run(db, run.id)
    findings = sort_findings(await list_findings_for_run(db, run.id))
    manifest = await build_manifest_view(db, submission_id=run.submission_id, spec=spec)
    return await persist_credit_memo(
        db,
        ctx=MemoContext(
            application=application,
            analysis_run=run,
            policy_profile=profile_row,
            submission=submission,
            metrics=metrics,
            findings=findings,
            manifest_entries=manifest["entries"],
            missing_required_documents=manifest["missing_required_documents"],
            unknown_page_numbers=manifest["unknown_page_numbers"],
            image_only_page_numbers=manifest["image_only_page_numbers"],
            decision=decision,
            decider=decider,
        ),
        decision_id=decision.id if decision is not None else None,
    )
