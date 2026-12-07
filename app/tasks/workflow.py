"""
app/tasks/workflow.py
---------------------
Celery entry points for workflow v2 (M12 §4.3). Thin: the work happens in
`app.services.analysis_graph` / `analysis_service`; this module handles runs, retries and the
per-process compiled graph.
"""

import logging
import uuid
from typing import Any

from langgraph.types import Command

from app.core.task_names import ANALYSIS_TASK, RESUME_ANALYSIS_TASK
from app.worker import _get_worker_checkpointer, celery_app, run_async

logger = logging.getLogger(__name__)

RETRY_COUNTDOWNS = (30, 120, 300)
_graphs: dict[int, Any] = {}


async def _graph() -> Any:
    """One compiled graph per worker process and checkpointer (M12 §4.4)."""
    from app.services.analysis_graph import build_graph

    checkpointer = await _get_worker_checkpointer()
    key = id(checkpointer)
    if key not in _graphs:
        _graphs[key] = build_graph(checkpointer=checkpointer)
    return _graphs[key]


async def execute_analysis(run_id: uuid.UUID, *, fresh: bool, graph: Any = None) -> dict[str, Any]:
    """Run the graph for an existing analysis run until the human gate. `fresh` starts the
    thread from the initial state; otherwise it continues from the last checkpoint (retry)."""
    from app.services.analysis_graph import initial_state, thread_config

    graph = graph or await _graph()
    config = thread_config(run_id)
    state = await graph.ainvoke(initial_state(run_id) if fresh else None, config)
    snapshot = await graph.aget_state(config)
    return {
        "analysis_run_id": str(run_id),
        "outcome": "awaiting_decision" if snapshot.next == ("human_gate",) else state.get("status"),
        "risk_tier": state.get("risk_tier"),
    }


async def execute_resume(
    run_id: uuid.UUID,
    decision: dict[str, Any],
    *,
    graph: Any = None,
    session_factory: Any = None,
) -> dict[str, Any]:
    """Resume a run paused at the human gate with the underwriter's decision. A run that is not
    AWAITING_DECISION is left alone (idempotent)."""
    from app.core.database import AsyncSessionLocal
    from app.domain.enums import AnalysisRunStatus
    from app.services.analysis_graph import thread_config
    from app.services.analysis_service import run_status
    from app.services.decision_service import DecisionPayload

    session_factory = session_factory or AsyncSessionLocal
    status = await run_status(session_factory, run_id)
    if status != str(AnalysisRunStatus.AWAITING_DECISION):
        return {"analysis_run_id": str(run_id), "outcome": f"not_awaiting:{status}"}
    payload = DecisionPayload.parse(decision)  # invalid → ValidationFailedError, no retry
    # Check the decider before resuming: once the graph consumes a decision past the human
    # gate, a rejected one would be replayed by every later resume.
    from app.repositories.analysis_repo import AnalysisRun
    from app.services.decision_service import check_decider

    async with session_factory() as db:
        await check_decider(db, await db.get(AnalysisRun, run_id), payload)
    graph = graph or await _graph()
    state = await graph.ainvoke(Command(resume=payload.as_dict()), thread_config(run_id))
    return {"analysis_run_id": str(run_id), "outcome": state.get("status")}


@celery_app.task(bind=True, name=ANALYSIS_TASK, max_retries=len(RETRY_COUNTDOWNS))
def run_analysis(self, submission_id: str, run_id: str | None = None) -> dict[str, Any]:
    """Analyse a PROCESSED submission up to the human gate. Retries continue the same run."""
    sub_id = uuid.UUID(submission_id)
    current: dict[str, Any] = {"run_id": uuid.UUID(run_id) if run_id else None}

    async def _go() -> dict[str, Any]:
        from app.core.database import AsyncSessionLocal
        from app.services.analysis_service import start_analysis_run

        fresh = current["run_id"] is None
        if fresh:
            start = await start_analysis_run(AsyncSessionLocal, sub_id)
            if start.run_id is None:
                logger.info("No analysis started for %s: %s", submission_id, start.reason)
                return {"analysis_run_id": None, "outcome": start.reason}
            current["run_id"] = start.run_id
        return await execute_analysis(current["run_id"], fresh=fresh)

    try:
        return run_async(_go())
    except Exception as exc:
        rid = current["run_id"]
        attempt = self.request.retries
        if attempt < len(RETRY_COUNTDOWNS):
            logger.warning(
                "run_analysis %s failed (attempt %d): %s",
                submission_id,
                attempt + 1,
                type(exc).__name__,
            )
            raise self.retry(
                exc=exc,
                countdown=RETRY_COUNTDOWNS[attempt],
                kwargs={"submission_id": submission_id, "run_id": str(rid) if rid else None},
            ) from exc
        logger.exception("run_analysis %s failed after retries", submission_id)
        if rid is not None:
            from app.core.database import AsyncSessionLocal
            from app.services.analysis_service import fail_run

            run_async(fail_run(AsyncSessionLocal, rid, type(exc).__name__))
        return {"analysis_run_id": str(rid) if rid else None, "outcome": "failed"}


@celery_app.task(bind=True, name=RESUME_ANALYSIS_TASK, max_retries=len(RETRY_COUNTDOWNS))
def resume_analysis(self, analysis_run_id: str, decision: dict[str, Any]) -> dict[str, Any]:
    """Record the underwriter's decision (idempotent on the run)."""
    from app.core.errors import LoanLensError

    try:
        return run_async(execute_resume(uuid.UUID(analysis_run_id), decision))
    except LoanLensError as exc:  # validation / forbidden / state: retrying cannot help
        logger.warning("resume_analysis %s rejected: %s", analysis_run_id, exc.code)
        return {"analysis_run_id": analysis_run_id, "outcome": f"rejected:{exc.code}"}
    except Exception as exc:
        attempt = self.request.retries
        if attempt < len(RETRY_COUNTDOWNS):
            raise self.retry(exc=exc, countdown=RETRY_COUNTDOWNS[attempt]) from exc
        logger.exception("resume_analysis %s failed after retries", analysis_run_id)
        return {"analysis_run_id": analysis_run_id, "outcome": "failed"}
