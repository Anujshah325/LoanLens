"""
app/services/decision_service.py
--------------------------------
M13 decision core: record the underwriter's decision for an analysis run. Called by the
workflow's `record_decision` node after the human gate (M12), never directly by the API.

P1-11 scope: validation, the decision row, the application's terminal status, run COMPLETED and
the DECISION_RECORDED audit event, all in one transaction and idempotent per run. The decision
API (comments rule, stale-analysis checks) and the memo arrive in P1-12.
"""

import hashlib
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import (
    CommentsRequiredError,
    ForbiddenError,
    InvalidStateError,
    NotFoundError,
    StaleAnalysisError,
    ValidationFailedError,
)
from app.core.task_names import RESUME_ANALYSIS_TASK
from app.domain.enums import (
    AnalysisRunStatus,
    ApplicationStatus,
    AuditEventType,
    DecisionType,
    ReviewerRole,
)
from app.repositories.analysis_repo import AnalysisRun, Finding, list_runs_for_application
from app.repositories.applications_repo import (
    LoanApplication,
    get_application_by_id_for_update,
)
from app.repositories.decisions_repo import Decision
from app.repositories.reviewers_repo import Reviewer
from app.repositories.submissions_repo import get_submission_by_id, list_submissions_for_application
from app.services.application_service import transition
from app.services.audit_service import Actor, append_event, canonical_json
from app.services.policy_service import get_profile_by_id
from app.services.reviewer_service import check_segregation_of_duties
from app.services.webhooks import enqueue_status_webhook

logger = logging.getLogger(__name__)

MAX_COMMENTS = 2000
RESULTING_STATUS = {
    DecisionType.APPROVED: ApplicationStatus.REFERRED_FOR_SANCTION,
    DecisionType.REJECTED: ApplicationStatus.REJECTED,
}


@dataclass(frozen=True)
class DecisionPayload:
    decision: DecisionType
    reviewer_id: uuid.UUID
    comments: str | None = None

    @classmethod
    def parse(cls, raw: dict) -> "DecisionPayload":
        """Validate the human-gate resume payload; raises ValidationFailedError."""
        if not isinstance(raw, dict):
            raise ValidationFailedError("Decision payload must be an object.")
        try:
            decision = DecisionType(str(raw.get("decision", "")).upper())
        except ValueError as exc:
            raise ValidationFailedError(
                "decision must be APPROVED or REJECTED.", details={"field": "decision"}
            ) from exc
        try:
            reviewer_id = uuid.UUID(str(raw.get("reviewer_id")))
        except ValueError as exc:
            raise ValidationFailedError(
                "reviewer_id must be a UUID.", details={"field": "reviewer_id"}
            ) from exc
        comments = raw.get("comments")
        comments = comments.strip() if isinstance(comments, str) else None
        if comments and len(comments) > MAX_COMMENTS:
            raise ValidationFailedError(
                f"comments must be at most {MAX_COMMENTS} characters.",
                details={"field": "comments"},
            )
        return cls(decision, reviewer_id, comments or None)

    def as_dict(self) -> dict:
        return {
            "decision": str(self.decision),
            "reviewer_id": str(self.reviewer_id),
            "comments": self.comments,
        }


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


async def _findings_digest(db: AsyncSession, run_id: uuid.UUID) -> str:
    """Stable digest of the findings the underwriter decided on (code, severity, values)."""
    rows = (await db.execute(select(Finding).where(Finding.analysis_run_id == run_id))).scalars()
    items = sorted(
        [
            {"code": f.code, "severity": f.severity, "source": f.source, "values": f.values}
            for f in rows
        ],
        key=canonical_json,
    )
    return _sha256(canonical_json({"findings": items}))


async def check_decider(db: AsyncSession, run: AnalysisRun, payload: DecisionPayload) -> Reviewer:
    """Only an active UNDERWRITER who did not create the application may decide it (D-024,
    R-11). Called before the graph is resumed (a rejected decision must never enter the
    checkpoint, or every later resume would replay it) and again inside the transaction."""
    reviewer = await db.get(Reviewer, payload.reviewer_id)
    if reviewer is None or not reviewer.is_active or reviewer.role != str(ReviewerRole.UNDERWRITER):
        raise ForbiddenError("Only an active UNDERWRITER can record a decision.")
    app_row = await db.get(LoanApplication, run.application_id)
    if app_row is not None and app_row.created_by == reviewer.id:
        raise ForbiddenError("The creator of an application cannot decide it (D-024).")
    return reviewer


async def record_decision(
    db: AsyncSession, analysis_run_id: uuid.UUID, payload: DecisionPayload
) -> Decision:
    """Record the decision once per run (a repeat returns the existing row). Commits."""
    existing = (
        await db.execute(select(Decision).where(Decision.analysis_run_id == analysis_run_id))
    ).scalar_one_or_none()
    if existing is not None:
        return existing

    run = (
        await db.execute(
            select(AnalysisRun)
            .where(AnalysisRun.id == analysis_run_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if run is None:
        raise InvalidStateError(
            "Analysis run not found.", details={"analysis_run_id": str(analysis_run_id)}
        )
    if run.status != str(AnalysisRunStatus.AWAITING_DECISION):
        raise InvalidStateError(
            f"Analysis run is {run.status}; a decision needs AWAITING_DECISION.",
            details={"current_status": run.status},
        )
    app_row = await get_application_by_id_for_update(db, run.application_id)
    reviewer = await check_decider(db, run, payload)

    now = datetime.now(UTC)
    resulting = RESULTING_STATUS[payload.decision]
    decision = Decision(
        id=uuid.uuid4(),
        application_id=run.application_id,
        analysis_run_id=run.id,
        decision=str(payload.decision),
        comments=payload.comments,
        reviewer_id=reviewer.id,
        decided_at=now,
        resulting_status=str(resulting),
    )
    db.add(decision)
    await db.flush()
    actor = Actor.reviewer(reviewer.id)
    app_row = await transition(
        db, run.application_id, resulting, actor=actor, reason="decision_recorded"
    )
    run.status = str(AnalysisRunStatus.COMPLETED)
    run.completed_at = now

    from app.services.review_package import generate_and_save_run_memo

    memo_hash: str | None = None
    try:
        async with db.begin_nested():
            final_memo = await generate_and_save_run_memo(
                db, application=app_row, run=run, decision=decision, decider=reviewer
            )
            memo_hash = final_memo.content_hash
    except Exception:
        logger.exception("Final memo generation failed for run %s", run.id)

    submission = await get_submission_by_id(db, run.submission_id)
    await append_event(
        db,
        event_type=AuditEventType.DECISION_RECORDED,
        actor=actor,
        application_id=run.application_id,
        analysis_run_id=run.id,
        payload={
            "decision_id": str(decision.id),
            "decision": str(payload.decision),
            "resulting_status": str(resulting),
            "risk_tier": run.risk_tier,
            "comments_hash": _sha256(payload.comments) if payload.comments else None,
            "findings_digest": await _findings_digest(db, run.id),
            "set_checksum": submission.set_checksum if submission else None,
            "memo_hash": memo_hash,
        },
    )
    await db.commit()
    enqueue_status_webhook(
        application_id=run.application_id,
        external_ref=app_row.external_ref,
        status=str(resulting),
        risk_tier=run.risk_tier,
    )
    logger.info(
        "Decision %s recorded for run %s -> %s",
        payload.decision,
        run.id,
        resulting,
        extra={"analysis_run_id": str(run.id), "application_id": str(run.application_id)},
    )
    return decision


def enqueue_decision_resume(analysis_run_id: uuid.UUID, payload: dict[str, object]) -> None:
    """Dispatch Celery resume task (thin wrapper so API never imports worker internals)."""
    from app.worker import celery_app

    celery_app.send_task(RESUME_ANALYSIS_TASK, args=[str(analysis_run_id), payload])


async def submit_decision(
    db: AsyncSession,
    *,
    application_id: uuid.UUID,
    reviewer: Reviewer,
    decision: DecisionType,
    comments: str | None,
    analysis_run_id: uuid.UUID,
) -> dict[str, str]:
    """Validate and accept an underwriter decision via POST /decision (M13 §4.2, API_SPEC §2.5)."""
    app_row = await get_application_by_id_for_update(db, application_id)
    if app_row is None:
        raise NotFoundError(
            f"Application '{application_id}' not found.",
            details={"application_id": str(application_id)},
        )

    check_segregation_of_duties(reviewer, app_row.created_by)

    if app_row.status != str(ApplicationStatus.IN_REVIEW):
        raise InvalidStateError(
            f"Application is {app_row.status}; decisions require IN_REVIEW.",
            details={"current_status": app_row.status},
        )

    subs = await list_submissions_for_application(db, application_id)
    runs = await list_runs_for_application(db, application_id)
    latest_sub = subs[0] if subs else None
    current_run = (
        next((r for r in runs if r.submission_id == latest_sub.id), None)
        if latest_sub is not None
        else (runs[0] if runs else None)
    )
    if (
        current_run is None
        or current_run.id != analysis_run_id
        or current_run.status != str(AnalysisRunStatus.AWAITING_DECISION)
    ):
        raise StaleAnalysisError(
            "Analysis run is stale or not awaiting decision.",
            details={
                "analysis_run_id": str(analysis_run_id),
                "current_run_id": str(current_run.id) if current_run is not None else None,
            },
        )

    cleaned_comments = comments.strip() if comments is not None else ""
    if len(cleaned_comments) > MAX_COMMENTS:
        raise ValidationFailedError(
            f"comments must be at most {MAX_COMMENTS} characters.",
            details={"field": "comments"},
        )

    _, spec = await get_profile_by_id(db, current_run.policy_profile_id)
    if (
        current_run.risk_tier is not None
        and current_run.risk_tier >= spec.review.comments_required_from_tier
        and not cleaned_comments
    ):
        raise CommentsRequiredError(
            f"Comments are required for risk tier {current_run.risk_tier} "
            f"(>= {spec.review.comments_required_from_tier}).",
            details={
                "field": "comments",
                "risk_tier": current_run.risk_tier,
                "required_from_tier": spec.review.comments_required_from_tier,
            },
        )

    app_id_str = str(app_row.id)
    run_id = current_run.id
    resume_payload: dict[str, object] = {
        "decision": str(decision),
        "comments": cleaned_comments or None,
        "reviewer_id": str(reviewer.id),
    }
    # Release any FOR UPDATE row lock held on `loan_applications` before dispatching the task.
    await db.rollback()
    enqueue_decision_resume(run_id, resume_payload)
    return {
        "status": "ACCEPTED",
        "application_id": app_id_str,
        "expected_status": str(RESULTING_STATUS[decision]),
    }
