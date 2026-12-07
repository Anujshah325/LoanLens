"""
app/services/analysis_service.py
--------------------------------
Analysis run lifecycle and the work done by each workflow node (M12 §4.2). The LangGraph wiring
lives in `app/services/analysis_graph.py`; this module holds plain async functions so each step
is testable on its own.

Every node opens its own session and commits its own work: a crash between nodes never loses a
finished step, and the checkpointed state only carries ids and small summaries (M12 §4.1).
"""

import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import PolicyProfileNotFoundError
from app.domain.enums import (
    AnalysisRunStatus,
    ApplicationStatus,
    AuditEventType,
    FindingCategory,
    FindingSource,
    SubmissionStatus,
)
from app.engine.catalogue import FINDING_CATALOGUE
from app.engine.metrics import compute_metrics
from app.engine.policy import PolicyProfileSpec, evaluate_tier
from app.prompts import classifier as classifier_prompt
from app.prompts import column_mapper as column_mapper_prompt
from app.prompts import splitter as splitter_prompt
from app.prompts import vision as vision_prompt
from app.repositories.analysis_repo import AnalysisRun, Finding
from app.repositories.applications_repo import (
    get_application_by_id,
    get_application_by_id_for_update,
)
from app.repositories.policies_repo import PolicyProfile
from app.repositories.submissions_repo import get_submission_by_id, get_submission_for_update
from app.services.application_service import ALLOWED_TRANSITIONS, transition
from app.services.audit_service import Actor, append_event
from app.services.classifier import build_classifier_inputs, classify_transactions
from app.services.metrics_service import build_metrics_input, compute_and_store_metrics
from app.services.policy_service import get_active_profile, get_profile_by_id
from app.services.reconciliation_service import reconcile_and_store
from app.services.review_package import generate_and_save_run_memo
from app.services.webhooks import enqueue_status_webhook

logger = logging.getLogger(__name__)

ACTOR = Actor.system("workflow")
SYSTEM_FINDING_NAMESPACE = uuid.UUID("7b3e9d10-4c2a-4f8e-9a61-2d5c8e0f1b37")
POLICY_UNAVAILABLE = "FND_SYS_POLICY_UNAVAILABLE"
SessionFactory = Callable[[], Any]


def prompt_versions() -> dict[str, str]:
    return {
        "splitter": splitter_prompt.PROMPT_VERSION,
        "column_mapper": column_mapper_prompt.PROMPT_VERSION,
        "classifier": classifier_prompt.PROMPT_VERSION,
        "vision": vision_prompt.PROMPT_VERSION,
    }


# --- run creation (task `run_analysis`) ----------------------------------------------------


@dataclass(frozen=True)
class RunStart:
    """Outcome of `start_analysis_run`: a new run to execute, or why nothing was started."""

    run_id: uuid.UUID | None
    reason: str  # "started" | "active_run_exists" | "submission_not_processed" | ...
    policy_unavailable: bool = False


async def _pin_profile(db: AsyncSession, key: str) -> tuple[PolicyProfile | None, bool]:
    """(profile row, unavailable?). The active version; else the latest version of the key
    (deactivated) so the run can still reach a human with FND_SYS_POLICY_UNAVAILABLE (D-053)."""
    try:
        row, _ = await get_active_profile(db, key)
        return row, False
    except PolicyProfileNotFoundError:
        latest = (
            await db.execute(
                select(PolicyProfile)
                .where(PolicyProfile.profile_key == key)
                .order_by(PolicyProfile.loaded_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        return latest, True


async def start_analysis_run(session_factory: SessionFactory, submission_id: uuid.UUID) -> RunStart:
    """Create the RUNNING analysis run for a PROCESSED submission (idempotent: refuses if an
    active run already exists for the application). Commits."""
    from app.services.llm import llm_identity

    async with session_factory() as db:
        sub = await get_submission_by_id(db, submission_id)
        if sub is None:
            return RunStart(None, "submission_not_found")
        app_row = await get_application_by_id_for_update(db, sub.application_id)
        sub = await get_submission_for_update(db, submission_id)
        if sub.status != str(SubmissionStatus.PROCESSED):
            return RunStart(None, f"submission_{sub.status.lower()}")
        if app_row.status != str(ApplicationStatus.PROCESSING):
            return RunStart(None, f"application_{app_row.status.lower()}")
        active = (
            await db.execute(
                select(AnalysisRun).where(
                    AnalysisRun.application_id == app_row.id,
                    AnalysisRun.status.in_(
                        (str(AnalysisRunStatus.RUNNING), str(AnalysisRunStatus.AWAITING_DECISION))
                    ),
                )
            )
        ).scalar_one_or_none()
        if active is not None:  # duplicate delivery or a run already in progress: no-op
            return RunStart(None, "active_run_exists")

        profile, unavailable = await _pin_profile(db, app_row.policy_profile_key)
        if profile is None:  # no version of the key exists at all: nothing to analyse against
            await append_event(
                db,
                event_type=AuditEventType.ANALYSIS_FAILED,
                actor=ACTOR,
                application_id=app_row.id,
                payload={
                    "submission_id": str(sub.id),
                    "reason": "policy_profile_missing",
                    "policy_profile_key": app_row.policy_profile_key,
                },
            )
            await transition(
                db,
                app_row.id,
                ApplicationStatus.FAILED,
                actor=ACTOR,
                reason="policy_profile_missing",
            )
            await db.commit()
            return RunStart(None, "policy_profile_missing", True)

        provider, model = llm_identity()
        run_id = uuid.uuid4()
        db.add(
            AnalysisRun(
                id=run_id,
                application_id=app_row.id,
                submission_id=sub.id,
                thread_id=str(run_id),
                status=str(AnalysisRunStatus.RUNNING),
                policy_profile_id=profile.id,
                prompt_versions=prompt_versions(),
                llm_provider=provider,
                llm_model=model,
                started_at=datetime.now(UTC),
            )
        )
        await db.commit()
        return RunStart(run_id, "started", unavailable)


async def fail_run(session_factory: SessionFactory, run_id: uuid.UUID, reason: str) -> bool:
    """Infrastructure failure after retries: run FAILED, application FAILED, audit. Commits.
    No-op unless the run is still RUNNING."""
    async with session_factory() as db:
        run = await db.get(AnalysisRun, run_id)
        if run is None or run.status != str(AnalysisRunStatus.RUNNING):
            return False
        await get_application_by_id_for_update(db, run.application_id)
        run = await _lock_run(db, run_id)
        if run.status != str(AnalysisRunStatus.RUNNING):
            return False
        run.status = str(AnalysisRunStatus.FAILED)
        run.failure_message = reason[:500]
        run.completed_at = datetime.now(UTC)
        app_row = await get_application_by_id(db, run.application_id)
        if ApplicationStatus.FAILED in ALLOWED_TRANSITIONS[ApplicationStatus(app_row.status)]:
            await transition(
                db,
                run.application_id,
                ApplicationStatus.FAILED,
                actor=ACTOR,
                reason="analysis_failed",
            )
        await append_event(
            db,
            event_type=AuditEventType.ANALYSIS_FAILED,
            actor=ACTOR,
            application_id=run.application_id,
            analysis_run_id=run.id,
            payload={"analysis_run_id": str(run.id), "reason": reason[:200]},
        )
        await db.commit()
        if app_row is not None and app_row.status == str(ApplicationStatus.FAILED):
            enqueue_status_webhook(
                application_id=run.application_id,
                external_ref=app_row.external_ref,
                status=str(ApplicationStatus.FAILED),
                risk_tier=run.risk_tier,
            )
        return True


# --- helpers used by the nodes -------------------------------------------------------------


async def _lock_run(db: AsyncSession, run_id: uuid.UUID) -> AnalysisRun:
    return (
        await db.execute(
            select(AnalysisRun)
            .where(AnalysisRun.id == run_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one()


async def run_status(session_factory: SessionFactory, run_id: uuid.UUID) -> str | None:
    async with session_factory() as db:
        run = await db.get(AnalysisRun, run_id)
        return run.status if run is not None else None


async def record_system_finding(
    session_factory: SessionFactory, run_id: uuid.UUID, code: str, node: str, error: str
) -> None:
    """Persist a SYSTEM finding for a failed node (once per run and code). Only the error class
    name is stored, never the message, which may contain document text. Commits."""
    category, severity = FINDING_CATALOGUE[code]
    assert category == FindingCategory.SYSTEM
    finding_id = uuid.uuid5(SYSTEM_FINDING_NAMESPACE, f"{run_id}:{code}")
    async with session_factory() as db:
        if await db.get(Finding, finding_id) is not None:
            return
        db.add(
            Finding(
                id=finding_id,
                analysis_run_id=run_id,
                code=code,
                category=str(category),
                severity=str(severity),
                source=str(FindingSource.SYSTEM),
                title=_SYSTEM_TITLES.get(code, "Automated step failed"),
                description=(
                    f"The automated '{node}' step did not complete ({error}). Its results are "
                    "missing or incomplete; review the documents manually."
                ),
                citations=[{"field": f"workflow:{node}"}],
                values={"node": node, "error_class": error},
                created_at=datetime.now(UTC),
            )
        )
        await db.commit()


_SYSTEM_TITLES = {
    "FND_SYS_CLASSIFIER_DEGRADED": "Transaction classification incomplete",
    "FND_SYS_METRICS_FAILED": "Financial metrics could not be computed",
    "FND_SYS_RECONCILIATION_FAILED": "Reconciliation checks could not run",
    "FND_SYS_AI_REVIEW_FAILED": "AI document review did not complete",
    POLICY_UNAVAILABLE: "Active policy profile unavailable",
}


@dataclass(frozen=True)
class RunContext:
    run: AnalysisRun
    spec: PolicyProfileSpec


async def _context(db: AsyncSession, run_id: uuid.UUID) -> RunContext:
    run = await db.get(AnalysisRun, run_id)
    _, spec = await get_profile_by_id(db, run.policy_profile_id)
    return RunContext(run, spec)


# --- node bodies ---------------------------------------------------------------------------


async def load_context(session_factory: SessionFactory, run_id: uuid.UUID) -> dict[str, Any]:
    async with session_factory() as db:
        ctx = await _context(db, run_id)
        row = await db.get(PolicyProfile, ctx.run.policy_profile_id)
        await append_event(
            db,
            event_type=AuditEventType.ANALYSIS_STARTED,
            actor=ACTOR,
            application_id=ctx.run.application_id,
            analysis_run_id=run_id,
            payload={
                "analysis_run_id": str(run_id),
                "submission_id": str(ctx.run.submission_id),
                "policy_profile_key": row.profile_key,
                "policy_profile_version": row.version,
                "policy_profile_active": row.is_active,
                "prompt_versions": ctx.run.prompt_versions,
                "llm_provider": ctx.run.llm_provider,
                "llm_model": ctx.run.llm_model,
            },
        )
        await db.commit()
        return {
            "application_id": str(ctx.run.application_id),
            "submission_id": str(ctx.run.submission_id),
            "policy_profile_id": str(ctx.run.policy_profile_id),
            "policy_unavailable": not row.is_active,
        }


async def classify(
    session_factory: SessionFactory, run_id: uuid.UUID, llm: Any | None
) -> dict[str, Any]:
    async with session_factory() as db:
        ctx = await _context(db, run_id)
        context, own_names = await build_classifier_inputs(
            db, ctx.run.application_id, ctx.run.submission_id
        )
        stats = await classify_transactions(
            db, run_id, ctx.run.submission_id, llm=llm, context=context, own_names=own_names
        )
        await db.commit()
        return stats.as_dict()


async def metrics(session_factory: SessionFactory, run_id: uuid.UUID) -> None:
    async with session_factory() as db:
        ctx = await _context(db, run_id)
        await compute_and_store_metrics(
            db,
            analysis_run_id=run_id,
            application_id=ctx.run.application_id,
            submission_id=ctx.run.submission_id,
            spec=ctx.spec,
        )
        await db.commit()


async def _current_metrics(db: AsyncSession, ctx: RunContext):
    """Unrounded metrics, recomputed (pure, deterministic) so findings and tier rules see exactly
    the values the engine produced, not the 6-dp persisted copies."""
    inp, _ = await build_metrics_input(
        db,
        analysis_run_id=ctx.run.id,
        application_id=ctx.run.application_id,
        submission_id=ctx.run.submission_id,
        spec=ctx.spec,
    )
    return compute_metrics(inp)


async def reconcile(session_factory: SessionFactory, run_id: uuid.UUID) -> int:
    async with session_factory() as db:
        ctx = await _context(db, run_id)
        findings = await reconcile_and_store(
            db,
            analysis_run_id=run_id,
            application_id=ctx.run.application_id,
            submission_id=ctx.run.submission_id,
            spec=ctx.spec,
            metrics=await _current_metrics(db, ctx),
        )
        await db.commit()
        return len(findings)


async def evaluate_policy(
    session_factory: SessionFactory, run_id: uuid.UUID, state: dict[str, Any]
) -> dict[str, Any]:
    """Tier the case, move the run to AWAITING_DECISION and the application to IN_REVIEW."""
    if state.get("policy_unavailable"):
        await record_system_finding(
            session_factory, run_id, POLICY_UNAVAILABLE, "evaluate_policy", "PolicyProfileInactive"
        )
    async with session_factory() as db:
        ctx = await _context(db, run_id)
        findings = list(
            (await db.execute(select(Finding).where(Finding.analysis_run_id == run_id))).scalars()
        )
        try:
            values = {m.key: m.value for m in await _current_metrics(db, ctx) if m.period is None}
        except Exception:  # metrics already failed earlier: tier on findings only
            logger.exception("Metrics unavailable for tiering run %s", run_id)
            values = {}
        try:
            result = evaluate_tier(findings, values, ctx.spec)
            tier, reasons = result.tier, [r.model_dump(mode="json") for r in result.reasons]
            final_severities, not_evaluable = result.final_severities, result.not_evaluable_metrics
        except Exception:  # never block the human gate: highest scrutiny instead (R-12)
            logger.exception("Tier evaluation failed for run %s; using tier 4", run_id)
            tier, reasons = 4, [{"source": "SYSTEM", "ref": "TIERING_FAILED", "tier": 4}]
            final_severities, not_evaluable = [f.severity for f in findings], []
        if any(f.code == POLICY_UNAVAILABLE for f in findings):
            tier = 4  # M12: an unavailable policy always gets the highest scrutiny
            reasons = [{"source": "FINDING", "ref": POLICY_UNAVAILABLE, "tier": 4}, *reasons]

        app_row = await get_application_by_id_for_update(db, ctx.run.application_id)
        run = await _lock_run(db, run_id)
        if run.status != str(AnalysisRunStatus.RUNNING):
            return {"status": "superseded"}
        now = datetime.now(UTC)
        run.risk_tier = tier
        run.tier_reasons = reasons
        run.status = str(AnalysisRunStatus.AWAITING_DECISION)
        run.awaiting_decision_at = now
        app_row = await transition(
            db,
            run.application_id,
            ApplicationStatus.IN_REVIEW,
            actor=ACTOR,
            reason="analysis_completed",
        )
        try:
            async with db.begin_nested():
                await generate_and_save_run_memo(db, application=app_row, run=run)
        except Exception:
            logger.exception("Draft memo generation failed for run %s", run_id)
        severities: dict[str, int] = {}
        for sev in final_severities:
            severities[str(sev)] = severities.get(str(sev), 0) + 1
        await append_event(
            db,
            event_type=AuditEventType.ANALYSIS_COMPLETED,
            actor=ACTOR,
            application_id=run.application_id,
            analysis_run_id=run_id,
            payload={
                "analysis_run_id": str(run_id),
                "risk_tier": tier,
                "tier_reasons": reasons,
                "findings_count": len(findings),
                "findings_by_severity": severities,
                "system_findings": sorted(f.code for f in findings if f.source == "SYSTEM"),
                "classification_stats": state.get("classification_stats"),
                "not_evaluable_metrics": not_evaluable,
            },
        )
        await db.commit()
        enqueue_status_webhook(
            application_id=run.application_id,
            external_ref=app_row.external_ref,
            status=str(ApplicationStatus.IN_REVIEW),
            risk_tier=tier,
        )
        return {"risk_tier": tier, "tier_reasons": reasons, "findings_count": len(findings)}
