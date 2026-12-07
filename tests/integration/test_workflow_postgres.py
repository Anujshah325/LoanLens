"""
Real PostgreSQL tests for workflow v2 (M12, P1-11): the graph runs on an ingested synthetic
application through classification, metrics, reconciliation and tiering to the human gate;
node failures become SYSTEM findings and still reach IN_REVIEW; resume records the decision
once. Skipped unless TEST_DATABASE_URL is set.
"""

# Fixtures are imported from other integration modules; ruff reports their use as redefinition.
# ruff: noqa: F811

from pathlib import Path

import pytest
from langgraph.checkpoint.memory import MemorySaver
from sqlalchemy import select, update

from app.core.errors import ForbiddenError, ValidationFailedError
from app.domain.enums import ReviewerRole
from app.repositories.analysis_repo import AnalysisMetric, AnalysisRun, Finding
from app.repositories.applications_repo import LoanApplication
from app.repositories.audit_repo import AuditEvent
from app.repositories.decisions_repo import Decision
from app.repositories.policies_repo import PolicyProfile
from app.services import analysis_service, ingestion_service
from app.services.analysis_graph import GraphDeps, build_graph
from app.services.analysis_service import fail_run, start_analysis_run
from app.services.audit_service import verify_events_chain
from app.services.document_pipeline import SplitterPipeline
from app.tasks.workflow import execute_analysis, execute_resume
from tests.integration.test_bank_extraction_postgres import case  # noqa: F401  (fixture)
from tests.integration.test_submissions_postgres import (  # noqa: F401  (fixtures)
    TEST_DB_URL,
    _add_file,
    _application,
    _complete,
    _open,
    _reviewer,
    enqueued,
    s3,
    session_factory,
)
from tests.unit.test_classifier import StubLLM

pytestmark = [
    pytest.mark.postgres,
    pytest.mark.skipif(not TEST_DB_URL, reason="TEST_DATABASE_URL is not set"),
]


def _labeller():
    """Deterministic stand-in for the classifier LLM."""

    def answer(item):
        return ("OPERATING_REVENUE" if item["direction"] == "CREDIT" else "SUPPLIER_PAYMENT"), "0.9"

    return StubLLM(answer)


async def _processed(factory, s3, case, tmp_path):
    intake = await _reviewer(factory)
    app_id = await _application(factory, intake)
    sub = await _open(factory, app_id, intake)
    await _add_file(factory, s3, app_id, sub.id, intake, case["form"], "APPLICATION_FORM")
    await _add_file(factory, s3, app_id, sub.id, intake, case["bank"], "BANK_STATEMENT")
    await _complete(factory, app_id, sub.id, intake)
    assert (
        await ingestion_service.ingest_submission(
            sub.id,
            session_factory=factory,
            temp_root=Path(tmp_path),
            pipeline=SplitterPipeline(llm_factory=lambda: None),
            on_processed=lambda _id: None,
        )
        == "processed"
    )
    return intake, app_id, sub.id


def _graph(factory, llm=None):
    return build_graph(
        GraphDeps(session_factory=factory, llm_factory=lambda purpose: llm),
        checkpointer=MemorySaver(),
    )


async def _start(factory, sub_id, graph):
    start = await start_analysis_run(factory, sub_id)
    assert start.reason == "started", start
    result = await execute_analysis(start.run_id, fresh=True, graph=graph)
    return start.run_id, result


async def _rows(factory, model, **where):
    async with factory() as db:
        stmt = select(model)
        for k, v in where.items():
            stmt = stmt.where(getattr(model, k) == v)
        return list((await db.execute(stmt)).scalars())


@pytest.mark.asyncio
async def test_end_to_end_reaches_review_then_records_decision_once(
    session_factory, s3, enqueued, case, tmp_path
):
    intake, app_id, sub_id = await _processed(session_factory, s3, case, tmp_path)
    graph = _graph(session_factory, _labeller())
    run_id, result = await _start(session_factory, sub_id, graph)

    assert result["outcome"] == "awaiting_decision"
    snapshot = await graph.aget_state({"configurable": {"thread_id": str(run_id)}})
    assert snapshot.next == ("human_gate",)
    (app_row,) = await _rows(session_factory, LoanApplication, id=app_id)
    (run,) = await _rows(session_factory, AnalysisRun, id=run_id)
    assert app_row.status == "IN_REVIEW"
    assert run.status == "AWAITING_DECISION" and run.awaiting_decision_at
    assert run.risk_tier == result["risk_tier"] and 1 <= run.risk_tier <= 4
    assert run.tier_reasons and run.prompt_versions["classifier"] == "v1.0.0"
    assert await _rows(session_factory, AnalysisMetric, analysis_run_id=run_id)
    findings = await _rows(session_factory, Finding, analysis_run_id=run_id)
    codes = {f.code for f in findings}
    assert {"FND_DOC_MISSING_REQUIRED", "FND_ID_NAME_MISMATCH"} <= codes
    assert not [f for f in findings if f.source == "SYSTEM"]  # every step succeeded
    events = [
        e.event_type for e in await _rows(session_factory, AuditEvent, analysis_run_id=run_id)
    ]
    assert events == ["ANALYSIS_STARTED", "ANALYSIS_COMPLETED"]

    # The application's creator may not decide it, and that attempt must not poison the run.
    with pytest.raises(ForbiddenError):
        await execute_resume(
            run_id,
            {"decision": "APPROVED", "reviewer_id": str(intake.id)},
            graph=graph,
            session_factory=session_factory,
        )
    with pytest.raises(ValidationFailedError):
        await execute_resume(
            run_id,
            {"decision": "MAYBE", "reviewer_id": str(intake.id)},
            graph=graph,
            session_factory=session_factory,
        )
    uw = await _reviewer(session_factory, ReviewerRole.UNDERWRITER)
    done = await execute_resume(
        run_id,
        {"decision": "APPROVED", "reviewer_id": str(uw.id), "comments": "  ok  "},
        graph=graph,
        session_factory=session_factory,
    )
    assert done["outcome"] == "decided"
    (app_row,) = await _rows(session_factory, LoanApplication, id=app_id)
    (run,) = await _rows(session_factory, AnalysisRun, id=run_id)
    (decision,) = await _rows(session_factory, Decision, analysis_run_id=run_id)
    assert app_row.status == "REFERRED_FOR_SANCTION" and app_row.decided_at
    assert run.status == "COMPLETED" and decision.comments == "ok"
    assert decision.reviewer_id == uw.id and decision.resulting_status == "REFERRED_FOR_SANCTION"
    recorded = [
        e
        for e in await _rows(session_factory, AuditEvent, analysis_run_id=run_id)
        if e.event_type == "DECISION_RECORDED"
    ]
    assert len(recorded) == 1 and len(recorded[0].payload["findings_digest"]) == 64

    again = await execute_resume(
        run_id,
        {"decision": "REJECTED", "reviewer_id": str(uw.id)},
        graph=graph,
        session_factory=session_factory,
    )
    assert again["outcome"] == "not_awaiting:COMPLETED"
    assert len(await _rows(session_factory, Decision, analysis_run_id=run_id)) == 1
    async with session_factory() as db:
        assert (await verify_events_chain(db))["chain_intact"] is True


@pytest.mark.asyncio
async def test_failed_nodes_become_system_findings_and_still_reach_review(
    session_factory, s3, enqueued, case, tmp_path, monkeypatch
):
    _, app_id, sub_id = await _processed(session_factory, s3, case, tmp_path)

    async def broken_metrics(*args, **kwargs):
        raise RuntimeError("secret page text that must not be stored")

    monkeypatch.setattr(analysis_service, "metrics", broken_metrics)
    run_id, result = await _start(session_factory, sub_id, _graph(session_factory, llm=None))

    assert result["outcome"] == "awaiting_decision"
    (app_row,) = await _rows(session_factory, LoanApplication, id=app_id)
    (run,) = await _rows(session_factory, AnalysisRun, id=run_id)
    assert app_row.status == "IN_REVIEW" and run.risk_tier >= 3
    system = {
        f.code: f
        for f in await _rows(session_factory, Finding, analysis_run_id=run_id)
        if f.source == "SYSTEM"
    }
    # No LLM → classification degraded; the metrics node crashed.
    assert set(system) == {"FND_SYS_CLASSIFIER_DEGRADED", "FND_SYS_METRICS_FAILED"}
    failed = system["FND_SYS_METRICS_FAILED"]
    assert failed.values == {"node": "compute_metrics", "error_class": "RuntimeError"}
    assert "secret" not in failed.description  # only the error class is stored
    assert failed.citations == [{"field": "workflow:compute_metrics"}]


@pytest.mark.asyncio
async def test_superseded_run_stops_at_the_next_node(
    session_factory, s3, enqueued, case, tmp_path, monkeypatch
):
    _, app_id, sub_id = await _processed(session_factory, s3, case, tmp_path)
    original = analysis_service.classify

    async def classify_then_superseded(factory, run_id, llm):
        stats = await original(factory, run_id, llm)
        async with factory() as db:  # a newer submission completed meanwhile (D-014)
            await db.execute(
                update(AnalysisRun).where(AnalysisRun.id == run_id).values(status="SUPERSEDED")
            )
            await db.commit()
        return stats

    monkeypatch.setattr(analysis_service, "classify", classify_then_superseded)
    run_id, result = await _start(session_factory, sub_id, _graph(session_factory, _labeller()))

    assert result["outcome"] == "superseded"
    (app_row,) = await _rows(session_factory, LoanApplication, id=app_id)
    assert app_row.status == "PROCESSING"  # never moved to IN_REVIEW
    events = [
        e.event_type for e in await _rows(session_factory, AuditEvent, analysis_run_id=run_id)
    ]
    assert events == ["ANALYSIS_STARTED"]
    assert not await _rows(session_factory, AnalysisMetric, analysis_run_id=run_id)


@pytest.mark.asyncio
async def test_inactive_policy_profile_forces_tier_four(
    session_factory, s3, enqueued, case, tmp_path
):
    _, app_id, sub_id = await _processed(session_factory, s3, case, tmp_path)
    async with session_factory() as db:
        await db.execute(
            update(PolicyProfile)
            .where(PolicyProfile.profile_key == "working_capital_small")
            .values(is_active=False)
        )
        await db.commit()
    run_id, result = await _start(session_factory, sub_id, _graph(session_factory, _labeller()))
    (run,) = await _rows(session_factory, AnalysisRun, id=run_id)
    assert run.risk_tier == 4 and run.tier_reasons[0]["ref"] == "FND_SYS_POLICY_UNAVAILABLE"
    codes = {f.code for f in await _rows(session_factory, Finding, analysis_run_id=run_id)}
    assert "FND_SYS_POLICY_UNAVAILABLE" in codes
    (app_row,) = await _rows(session_factory, LoanApplication, id=app_id)
    assert app_row.status == "IN_REVIEW"


@pytest.mark.asyncio
async def test_start_is_idempotent_and_infrastructure_failure_fails_the_run(
    session_factory, s3, enqueued, case, tmp_path, monkeypatch
):
    _, app_id, sub_id = await _processed(session_factory, s3, case, tmp_path)

    async def broken_context(*args, **kwargs):
        raise ConnectionError("db went away")

    monkeypatch.setattr(analysis_service, "load_context", broken_context)
    start = await start_analysis_run(session_factory, sub_id)
    assert (await start_analysis_run(session_factory, sub_id)).reason == "active_run_exists"
    with pytest.raises(ConnectionError):  # load_context is infrastructure: no SYSTEM finding
        await execute_analysis(start.run_id, fresh=True, graph=_graph(session_factory))
    # What the task does once its retries are exhausted:
    assert await fail_run(session_factory, start.run_id, "ConnectionError")
    (run,) = await _rows(session_factory, AnalysisRun, id=start.run_id)
    (app_row,) = await _rows(session_factory, LoanApplication, id=app_id)
    assert run.status == "FAILED" and app_row.status == "FAILED"
    assert "ANALYSIS_FAILED" in [
        e.event_type for e in await _rows(session_factory, AuditEvent, analysis_run_id=start.run_id)
    ]
    assert not await fail_run(session_factory, start.run_id, "again")


@pytest.mark.asyncio
async def test_rejection_path(session_factory, s3, enqueued, case, tmp_path):
    _, app_id, sub_id = await _processed(session_factory, s3, case, tmp_path)
    graph = _graph(session_factory, _labeller())
    run_id, _ = await _start(session_factory, sub_id, graph)
    uw = await _reviewer(session_factory, ReviewerRole.UNDERWRITER)
    await execute_resume(
        run_id,
        {"decision": "REJECTED", "reviewer_id": str(uw.id)},
        graph=graph,
        session_factory=session_factory,
    )
    (app_row,) = await _rows(session_factory, LoanApplication, id=app_id)
    assert app_row.status == "REJECTED"
