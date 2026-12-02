"""
app/services/application_service.py
-----------------------------------
M03 Loan Applications service: creation, declared validation, policy ticket/tenure
checks, lifecycle state machine, read models, patching, and retry.
"""

import hashlib
import hmac
import json
import logging
import uuid
from datetime import UTC, datetime
from decimal import Decimal

from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.errors import (
    DuplicateExternalRefError,
    InvalidStateError,
    NotFoundError,
    TicketOutOfRangeError,
    ValidationFailedError,
)
from app.core.task_names import ANALYSIS_TASK, INGESTION_TASK
from app.domain.enums import ApplicationStatus, AuditEventType, ReviewerRole, SubmissionStatus
from app.domain.models import (
    AnalysisRunSummary,
    ApplicationView,
    DecisionSummary,
    LoanApplicationCreate,
    LoanApplicationPatch,
    SubmissionSummary,
)
from app.repositories.analysis_repo import AnalysisRun
from app.repositories.applications_repo import (
    LoanApplication,
    get_application_by_external_ref,
    get_application_by_id,
    get_application_by_id_for_update,
    get_decisions_for_apps,
    get_latest_runs_for_apps,
    get_latest_submissions_for_apps,
    insert_application,
    list_applications,
)
from app.repositories.decisions_repo import Decision
from app.repositories.reviewers_repo import Reviewer
from app.repositories.submissions_repo import (
    Submission,
    get_submission_for_update,
    list_submissions_for_application,
)
from app.services.audit_service import Actor, append_event
from app.services.policy_service import get_active_profile

logger = logging.getLogger(__name__)

ALLOWED_TRANSITIONS: dict[ApplicationStatus, set[ApplicationStatus]] = {
    ApplicationStatus.DRAFT: {ApplicationStatus.SUBMITTED},
    ApplicationStatus.SUBMITTED: {ApplicationStatus.PROCESSING, ApplicationStatus.FAILED},
    ApplicationStatus.PROCESSING: {
        ApplicationStatus.IN_REVIEW,
        ApplicationStatus.FAILED,
        ApplicationStatus.PROCESSING,
    },
    ApplicationStatus.IN_REVIEW: {
        ApplicationStatus.REFERRED_FOR_SANCTION,
        ApplicationStatus.REJECTED,
        ApplicationStatus.PROCESSING,
    },
    ApplicationStatus.FAILED: {ApplicationStatus.PROCESSING},
    ApplicationStatus.REFERRED_FOR_SANCTION: set(),
    ApplicationStatus.REJECTED: set(),
}

_WEBHOOK_STATUSES = frozenset(
    {
        ApplicationStatus.IN_REVIEW,
        ApplicationStatus.REFERRED_FOR_SANCTION,
        ApplicationStatus.REJECTED,
        ApplicationStatus.FAILED,
    }
)


def _format_money(val: Decimal | None) -> str | None:
    if val is None:
        return None
    return f"{val:.2f}"


def _format_ratio(val: Decimal | None) -> str | None:
    if val is None:
        return None
    return f"{val:.6f}"


def _to_application_view(
    app_row: LoanApplication,
    *,
    submission: Submission | None = None,
    analysis_run: AnalysisRun | None = None,
    decision: Decision | None = None,
) -> ApplicationView:
    sub_summary = (
        SubmissionSummary(
            id=submission.id,
            version_no=submission.version_no,
            status=submission.status,
            page_count=submission.page_count,
        )
        if submission is not None
        else None
    )
    run_summary = (
        AnalysisRunSummary(
            id=analysis_run.id,
            status=analysis_run.status,
            risk_tier=analysis_run.risk_tier,
        )
        if analysis_run is not None
        else None
    )
    dec_summary = (
        DecisionSummary(
            decision=decision.decision,
            reviewer_id=decision.reviewer_id,
            decided_at=decision.decided_at,
        )
        if decision is not None
        and app_row.status
        in {
            str(ApplicationStatus.REFERRED_FOR_SANCTION),
            str(ApplicationStatus.REJECTED),
        }
        else None
    )
    return ApplicationView(
        id=app_row.id,
        external_ref=app_row.external_ref,
        policy_profile_key=app_row.policy_profile_key,
        status=app_row.status,
        business_name=app_row.business_name,
        applicant_name=app_row.applicant_name,
        declared_pan=app_row.declared_pan,
        declared_gstin=app_row.declared_gstin,
        requested_amount=f"{app_row.requested_amount:.2f}",
        requested_tenure_months=app_row.requested_tenure_months,
        requested_interest_rate_annual=_format_ratio(app_row.requested_interest_rate_annual),
        declared_monthly_revenue=f"{app_row.declared_monthly_revenue:.2f}",
        declared_annual_turnover=_format_money(app_row.declared_annual_turnover),
        declared_existing_emi_total=f"{app_row.declared_existing_emi_total:.2f}",
        loan_purpose=app_row.loan_purpose,
        created_by=app_row.created_by,
        created_at=app_row.created_at,
        updated_at=app_row.updated_at,
        submitted_at=app_row.submitted_at,
        decided_at=app_row.decided_at,
        latest_submission=sub_summary,
        current_analysis_run=run_summary,
        decision=dec_summary,
    )


_EXTERNAL_REF_CONSTRAINT = "uq_loan_applications_external_ref"


def _is_external_ref_violation(exc: IntegrityError) -> bool:
    """Only the external_ref unique constraint means 'duplicate external_ref'; anything else
    (FK, CHECK) is a real error and must not be disguised as a 409."""
    return _EXTERNAL_REF_CONSTRAINT in str(exc.orig if exc.orig is not None else exc)


_MONEY_FIELDS = frozenset(
    {
        "requested_amount",
        "declared_monthly_revenue",
        "declared_annual_turnover",
        "declared_existing_emi_total",
    }
)


def _audit_str(field_name: str, value: object) -> object:
    """Float-free audit value at the DB scale (money 2 dp, rate 6 dp), matching the
    APPLICATION_CREATED payload so old/new values compare cleanly (M14 §3.1)."""
    if isinstance(value, Decimal):
        if field_name in _MONEY_FIELDS:
            return _format_money(value)
        if field_name == "requested_interest_rate_annual":
            return _format_ratio(value)
        return str(value)
    return value


async def _validate_profile_ranges(
    db: AsyncSession,
    *,
    profile_key: str,
    requested_amount: Decimal,
    requested_tenure_months: int,
) -> None:
    _, spec = await get_active_profile(db, profile_key)
    if not (spec.ticket_size.min <= requested_amount <= spec.ticket_size.max):
        raise TicketOutOfRangeError(
            f"requested_amount {requested_amount} is outside profile '{profile_key}' "
            f"ticket_size range [{spec.ticket_size.min}, {spec.ticket_size.max}].",
            details={
                "field": "requested_amount",
                "value": str(requested_amount),
                "min": str(spec.ticket_size.min),
                "max": str(spec.ticket_size.max),
            },
        )
    if not (spec.tenure_months.min <= requested_tenure_months <= spec.tenure_months.max):
        raise TicketOutOfRangeError(
            f"requested_tenure_months {requested_tenure_months} is outside profile "
            f"'{profile_key}' tenure_months range "
            f"[{spec.tenure_months.min}, {spec.tenure_months.max}].",
            details={
                "field": "requested_tenure_months",
                "value": requested_tenure_months,
                "min": spec.tenure_months.min,
                "max": spec.tenure_months.max,
            },
        )


def _check_visibility(app_row: LoanApplication | None, reviewer: Reviewer) -> LoanApplication:
    if app_row is None:
        raise NotFoundError("Application not found.")
    if reviewer.role == str(ReviewerRole.INTAKE) and app_row.created_by != reviewer.id:
        raise NotFoundError("Application not found.")
    return app_row


async def _emit_status_webhook(
    app_row: LoanApplication,
    *,
    risk_tier: int | None = None,
) -> None:
    """Best-effort webhook notification when application enters a key status (M03 §4.3)."""
    if not settings.WEBHOOK_URL:
        return
    import httpx

    payload = {
        "event": "APPLICATION_STATUS_CHANGED",
        "application_id": str(app_row.id),
        "external_ref": app_row.external_ref,
        "status": app_row.status,
        "risk_tier": risk_tier,
        "occurred_at": datetime.now(UTC).isoformat(),
    }
    body_bytes = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if settings.WEBHOOK_SECRET:
        sig = hmac.new(
            settings.WEBHOOK_SECRET.encode("utf-8"), body_bytes, hashlib.sha256
        ).hexdigest()
        headers["X-LoanLens-Signature"] = f"sha256={sig}"
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            await client.post(settings.WEBHOOK_URL, content=body_bytes, headers=headers)
    except Exception:
        logger.warning(
            "Webhook delivery failed for application %s status %s",
            app_row.id,
            app_row.status,
        )


async def transition(
    db: AsyncSession,
    application_id: uuid.UUID,
    to: ApplicationStatus,
    *,
    actor: Actor,
    reason: str,
) -> LoanApplication:
    """
    Atomically transition a LoanApplication to `to` using SELECT ... FOR UPDATE.
    All status changes must pass through this function (M03 §4.3).
    """
    app_row = await get_application_by_id_for_update(db, application_id)
    if app_row is None:
        raise NotFoundError(
            f"Application '{application_id}' not found.",
            details={"application_id": str(application_id)},
        )

    current = ApplicationStatus(app_row.status)
    if to not in ALLOWED_TRANSITIONS[current]:
        raise InvalidStateError(
            f"Application is {current}; transition to {to} is not allowed.",
            details={"current_status": str(current), "requested_status": str(to)},
        )

    now = datetime.now(UTC)
    app_row.status = str(to)
    app_row.updated_at = now
    if to == ApplicationStatus.SUBMITTED and app_row.submitted_at is None:
        app_row.submitted_at = now
    if to in {ApplicationStatus.REFERRED_FOR_SANCTION, ApplicationStatus.REJECTED}:
        app_row.decided_at = now

    await db.flush()
    logger.info(
        "Application %s transitioned %s -> %s by %s (%s)",
        app_row.id,
        current,
        to,
        actor.actor_id,
        reason,
        extra={"application_id": str(app_row.id)},
    )
    return app_row


async def create_application(
    db: AsyncSession,
    *,
    reviewer: Reviewer,
    data: LoanApplicationCreate,
) -> ApplicationView:
    """Create a DRAFT application, validate against active policy profile, and audit."""
    await _validate_profile_ranges(
        db,
        profile_key=data.policy_profile_key,
        requested_amount=data.requested_amount,
        requested_tenure_months=data.requested_tenure_months,
    )

    if data.external_ref is not None:
        existing = await get_application_by_external_ref(db, data.external_ref)
        if existing is not None:
            raise DuplicateExternalRefError(
                f"external_ref '{data.external_ref}' already exists.",
                details={"external_ref": data.external_ref},
            )

    now = datetime.now(UTC)
    app_row = LoanApplication(
        id=uuid.uuid4(),
        external_ref=data.external_ref,
        policy_profile_key=data.policy_profile_key,
        status=str(ApplicationStatus.DRAFT),
        business_name=data.business_name,
        applicant_name=data.applicant_name,
        declared_pan=data.declared_pan,
        declared_gstin=data.declared_gstin,
        requested_amount=data.requested_amount,
        requested_tenure_months=data.requested_tenure_months,
        requested_interest_rate_annual=data.requested_interest_rate_annual,
        declared_monthly_revenue=data.declared_monthly_revenue,
        declared_annual_turnover=data.declared_annual_turnover,
        declared_existing_emi_total=data.declared_existing_emi_total,
        loan_purpose=data.loan_purpose,
        created_by=reviewer.id,
        created_at=now,
        updated_at=now,
    )

    try:
        await insert_application(db, app_row)
    except IntegrityError as exc:
        await db.rollback()
        if not _is_external_ref_violation(exc):
            raise
        raise DuplicateExternalRefError(
            f"external_ref '{data.external_ref}' already exists.",
            details={"external_ref": data.external_ref},
        ) from exc

    await append_event(
        db,
        event_type=AuditEventType.APPLICATION_CREATED,
        actor=Actor.reviewer(reviewer.id),
        application_id=app_row.id,
        payload={
            "application_id": str(app_row.id),
            "policy_profile_key": app_row.policy_profile_key,
            "external_ref": app_row.external_ref,
            "declared_pan": app_row.declared_pan,
            "declared_gstin": app_row.declared_gstin,
            "declared": {
                "requested_amount": f"{app_row.requested_amount:.2f}",
                "requested_tenure_months": app_row.requested_tenure_months,
                "requested_interest_rate_annual": _format_ratio(
                    app_row.requested_interest_rate_annual
                ),
                "declared_monthly_revenue": f"{app_row.declared_monthly_revenue:.2f}",
                "declared_annual_turnover": _format_money(app_row.declared_annual_turnover),
                "declared_existing_emi_total": f"{app_row.declared_existing_emi_total:.2f}",
            },
        },
    )
    await db.commit()
    return _to_application_view(app_row)


async def get_application_view(
    db: AsyncSession,
    *,
    application_id: uuid.UUID,
    reviewer: Reviewer,
) -> ApplicationView:
    """Return a single ApplicationView enforcing INTAKE visibility."""
    app_row = _check_visibility(await get_application_by_id(db, application_id), reviewer)
    subs = await get_latest_submissions_for_apps(db, [app_row.id])
    runs = await get_latest_runs_for_apps(db, [app_row.id])
    decs = await get_decisions_for_apps(db, [app_row.id])
    return _to_application_view(
        app_row,
        submission=subs.get(app_row.id),
        analysis_run=runs.get(app_row.id),
        decision=decs.get(app_row.id),
    )


def _parse_list_cursor(
    cursor: str | None, *, is_in_review: bool
) -> tuple[int | None, datetime | None, uuid.UUID | None]:
    if not cursor:
        return None, None, None
    try:
        parts = cursor.split("|")
        if is_in_review:
            if len(parts) != 3:
                raise ValueError("Expected 3 cursor parts")
            return int(parts[0]), datetime.fromisoformat(parts[1]), uuid.UUID(parts[2])
        if len(parts) != 2:
            raise ValueError("Expected 2 cursor parts")
        return None, datetime.fromisoformat(parts[0]), uuid.UUID(parts[1])
    except ValueError as exc:
        raise ValidationFailedError("Invalid pagination cursor.") from exc


async def list_applications_view(
    db: AsyncSession,
    *,
    reviewer: Reviewer,
    status: ApplicationStatus | None = None,
    policy_profile_key: str | None = None,
    min_tier: int | None = None,
    limit: int = 50,
    cursor: str | None = None,
) -> tuple[list[ApplicationView], str | None]:
    """List applications with role scoping, IN_REVIEW priority sort, and cursor pagination."""
    is_in_review = status == ApplicationStatus.IN_REVIEW
    c_tier, c_ts, c_id = _parse_list_cursor(cursor, is_in_review=is_in_review)
    created_by = reviewer.id if reviewer.role == str(ReviewerRole.INTAKE) else None

    rows = await list_applications(
        db,
        status=str(status) if status is not None else None,
        policy_profile_key=policy_profile_key,
        min_tier=min_tier,
        created_by=created_by,
        limit=limit + 1,
        cursor_tier=c_tier,
        cursor_created_at=c_ts,
        cursor_id=c_id,
    )

    next_cursor: str | None = None
    if len(rows) > limit:
        rows = rows[:limit]
        last_app, last_tier = rows[-1]
        ts_cursor = last_app.created_at.astimezone(UTC).isoformat().replace("+00:00", "Z")
        if is_in_review:
            tier_val = last_tier if last_tier is not None else 0
            next_cursor = f"{tier_val}|{ts_cursor}|{last_app.id}"
        else:
            next_cursor = f"{ts_cursor}|{last_app.id}"

    app_ids = [app_row.id for app_row, _ in rows]
    subs = await get_latest_submissions_for_apps(db, app_ids)
    runs = await get_latest_runs_for_apps(db, app_ids)
    decs = await get_decisions_for_apps(db, app_ids)

    views = [
        _to_application_view(
            app_row,
            submission=subs.get(app_row.id),
            analysis_run=runs.get(app_row.id),
            decision=decs.get(app_row.id),
        )
        for app_row, _ in rows
    ]
    return views, next_cursor


async def patch_application(
    db: AsyncSession,
    *,
    application_id: uuid.UUID,
    reviewer: Reviewer,
    patch: LoanApplicationPatch,
) -> ApplicationView:
    """Update a DRAFT application's declared figures/metadata."""
    app_row = _check_visibility(await get_application_by_id(db, application_id), reviewer)
    if app_row.status != str(ApplicationStatus.DRAFT):
        raise InvalidStateError(
            f"Application is {app_row.status}; PATCH is only allowed in DRAFT.",
            details={"current_status": app_row.status},
        )

    merged_data: dict[str, object] = {
        "external_ref": app_row.external_ref,
        "policy_profile_key": app_row.policy_profile_key,
        "business_name": app_row.business_name,
        "applicant_name": app_row.applicant_name,
        "declared_pan": app_row.declared_pan,
        "declared_gstin": app_row.declared_gstin,
        "requested_amount": app_row.requested_amount,
        "requested_tenure_months": app_row.requested_tenure_months,
        "requested_interest_rate_annual": app_row.requested_interest_rate_annual,
        "declared_monthly_revenue": app_row.declared_monthly_revenue,
        "declared_annual_turnover": app_row.declared_annual_turnover,
        "declared_existing_emi_total": app_row.declared_existing_emi_total,
        "loan_purpose": app_row.loan_purpose,
    }
    for field_name in patch.model_fields_set:
        merged_data[field_name] = getattr(patch, field_name)

    try:
        validated = LoanApplicationCreate.model_validate(merged_data)
    except ValidationError as exc:
        if any("declared_gstin" in str(err.get("msg", "")) for err in exc.errors()):
            raise ValidationFailedError(
                "declared_gstin does not match declared_pan.",
                details={"field": "declared_gstin"},
            ) from exc
        raise ValidationFailedError(
            "Validation failed updating application.",
            details={
                "fields": [
                    {"loc": [str(p) for p in err.get("loc", ())], "msg": err.get("msg", "")}
                    for err in exc.errors()
                ]
            },
        ) from exc

    await _validate_profile_ranges(
        db,
        profile_key=validated.policy_profile_key,
        requested_amount=validated.requested_amount,
        requested_tenure_months=validated.requested_tenure_months,
    )

    if validated.external_ref is not None and validated.external_ref != app_row.external_ref:
        existing = await get_application_by_external_ref(db, validated.external_ref)
        if existing is not None and existing.id != app_row.id:
            raise DuplicateExternalRefError(
                f"external_ref '{validated.external_ref}' already exists.",
                details={"external_ref": validated.external_ref},
            )

    # Record exactly what changes (old → new) BEFORE applying it, so the audit ledger always
    # knows which declared figures the analysis was compared against (R-14).
    changes: dict[str, dict[str, object]] = {}
    for field_name in merged_data:
        old_value = getattr(app_row, field_name)
        new_value = getattr(validated, field_name)
        if old_value != new_value:
            changes[field_name] = {
                "from": _audit_str(field_name, old_value),
                "to": _audit_str(field_name, new_value),
            }
    if not changes:
        return await get_application_view(db, application_id=app_row.id, reviewer=reviewer)

    app_row.external_ref = validated.external_ref
    app_row.policy_profile_key = validated.policy_profile_key
    app_row.business_name = validated.business_name
    app_row.applicant_name = validated.applicant_name
    app_row.declared_pan = validated.declared_pan
    app_row.declared_gstin = validated.declared_gstin
    app_row.requested_amount = validated.requested_amount
    app_row.requested_tenure_months = validated.requested_tenure_months
    app_row.requested_interest_rate_annual = validated.requested_interest_rate_annual
    app_row.declared_monthly_revenue = validated.declared_monthly_revenue
    app_row.declared_annual_turnover = validated.declared_annual_turnover
    app_row.declared_existing_emi_total = validated.declared_existing_emi_total
    app_row.loan_purpose = validated.loan_purpose
    app_row.updated_at = datetime.now(UTC)

    await append_event(
        db,
        event_type=AuditEventType.APPLICATION_UPDATED,
        actor=Actor.reviewer(reviewer.id),
        application_id=app_row.id,
        payload={"application_id": str(app_row.id), "changes": changes},
    )

    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        if not _is_external_ref_violation(exc):
            raise
        raise DuplicateExternalRefError(
            f"external_ref '{validated.external_ref}' already exists.",
            details={"external_ref": validated.external_ref},
        ) from exc

    return await get_application_view(db, application_id=app_row.id, reviewer=reviewer)


def enqueue_submission_processing(submission_id: uuid.UUID) -> None:
    """Dispatch the Celery ingestion task for a submission (M04)."""
    from app.worker import celery_app

    celery_app.send_task(INGESTION_TASK, args=[str(submission_id)])


def enqueue_analysis(submission_id: uuid.UUID) -> None:
    """Dispatch the analysis workflow for a processed submission (M12, P1-11)."""
    from app.worker import celery_app

    celery_app.send_task(ANALYSIS_TASK, args=[str(submission_id)])


_RETRYABLE_SUBMISSION_STATUSES = frozenset(
    {
        str(SubmissionStatus.FAILED),  # ingestion failed → re-run ingestion
        str(SubmissionStatus.RECEIVED),  # enqueue was lost → run ingestion
        str(SubmissionStatus.PROCESSING),  # worker died mid-run → run ingestion again
        str(SubmissionStatus.PROCESSED),  # analysis failed → re-run analysis only
    }
)


async def retry_application(
    db: AsyncSession,
    *,
    application_id: uuid.UUID,
    reviewer: Reviewer,
) -> dict[str, str]:
    """Retry a FAILED application from its current submission (M03, API_SPEC §2.2).

    Ingestion only runs submissions that are RECEIVED/PROCESSING, so a FAILED submission is
    reset to RECEIVED first; a PROCESSED one only needs the analysis re-run.
    """
    _check_visibility(await get_application_by_id(db, application_id), reviewer)
    app_row = await get_application_by_id_for_update(db, application_id)
    if app_row is None or app_row.status != str(ApplicationStatus.FAILED):
        current = app_row.status if app_row is not None else None
        raise InvalidStateError(
            f"Application is {current}; retry is only allowed in FAILED.",
            details={"current_status": current},
        )

    current_sub = next(
        (
            s
            for s in await list_submissions_for_application(db, application_id)
            if s.status in _RETRYABLE_SUBMISSION_STATUSES
        ),
        None,
    )
    if current_sub is None:
        raise InvalidStateError(
            "Cannot retry: the application has no completed submission. "
            "Open and complete a submission instead.",
            details={"application_id": str(application_id)},
        )
    sub = await get_submission_for_update(db, current_sub.id)
    assert sub is not None
    rerun_analysis_only = sub.status == str(SubmissionStatus.PROCESSED)
    if sub.status == str(SubmissionStatus.FAILED):
        sub.status = str(SubmissionStatus.RECEIVED)
        sub.failure_code = None
        sub.failure_message = None

    await transition(
        db,
        application_id,
        ApplicationStatus.PROCESSING,
        actor=Actor.reviewer(reviewer.id),
        reason="retry_failed_application",
    )
    await db.commit()

    if rerun_analysis_only:
        enqueue_analysis(sub.id)
    else:
        enqueue_submission_processing(sub.id)
    return {
        "status": "ACCEPTED",
        "application_id": str(application_id),
        "submission_id": str(sub.id),
    }
