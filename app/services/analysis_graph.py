"""
app/services/analysis_graph.py
------------------------------
Workflow v2 (M12 §4): the LangGraph state machine for one analysis run.

    START → load_context → classify_transactions → compute_metrics → reconcile → ai_review
          → evaluate_policy → human_gate → record_decision → END

Every edge is linear except an exit to END when the run was superseded (checked before each
node). `record_decision` is reachable only from `human_gate`, which pauses with `interrupt()`
(D-012, D-022). A failing analysis node records a SYSTEM finding and the run continues to the
human gate (R-12); the state only carries ids and small summaries (M12 §4.1).
"""

import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from app.domain.enums import AnalysisRunStatus
from app.services import analysis_service as svc

logger = logging.getLogger(__name__)

STOP_STATUSES = frozenset({str(AnalysisRunStatus.SUPERSEDED), str(AnalysisRunStatus.FAILED)})


class AnalysisState(TypedDict, total=False):
    analysis_run_id: str
    application_id: str
    submission_id: str
    policy_profile_id: str
    policy_unavailable: bool
    classification_stats: dict | None
    metrics_computed: bool
    findings_count: int
    system_findings: list[str]
    risk_tier: int | None
    tier_reasons: list[dict]
    decision: dict | None
    status: str


def initial_state(run_id: uuid.UUID) -> AnalysisState:
    return AnalysisState(
        analysis_run_id=str(run_id),
        classification_stats=None,
        metrics_computed=False,
        findings_count=0,
        system_findings=[],
        risk_tier=None,
        tier_reasons=[],
        decision=None,
        status="created",
    )


def _default_llm(purpose: str) -> Any | None:
    from app.services.llm import get_llm

    try:
        return get_llm(purpose)  # type: ignore[arg-type]
    except Exception:
        logger.exception("LLM for %s unavailable", purpose)
        return None


@dataclass
class GraphDeps:
    """What the nodes need from outside: injectable for tests."""

    session_factory: Callable[[], Any] = field(default=None)  # type: ignore[assignment]
    llm_factory: Callable[[str], Any | None] = _default_llm

    def __post_init__(self) -> None:
        if self.session_factory is None:
            from app.core.database import AsyncSessionLocal

            self.session_factory = AsyncSessionLocal


Body = Callable[[GraphDeps, AnalysisState], Awaitable[dict[str, Any] | None]]


def _node(name: str, body: Body, failure_code: str | None, deps: GraphDeps):
    """Wrap a node body: stop if the run was superseded; on failure of an analysis step,
    persist a SYSTEM finding (error class only) and continue (R-12)."""

    async def node(state: AnalysisState) -> dict[str, Any]:
        run_id = uuid.UUID(state["analysis_run_id"])
        if await svc.run_status(deps.session_factory, run_id) in STOP_STATUSES:
            logger.info("Run %s stopped before %s (superseded/failed)", run_id, name)
            return {"status": "superseded"}
        started = time.perf_counter()
        logger.info("Node %s started", name, extra={"analysis_run_id": str(run_id)})
        try:
            update = dict(await body(deps, state) or {})
        except Exception as exc:
            if failure_code is None:
                raise  # infrastructure step: the task retries, then fails the run
            logger.exception("Node %s failed for run %s", name, run_id)
            await svc.record_system_finding(
                deps.session_factory, run_id, failure_code, name, type(exc).__name__
            )
            update = {
                "system_findings": [*state.get("system_findings", []), failure_code],
                "status": f"{name}_failed",
            }
        update.setdefault("status", f"{name}_done")
        logger.info(
            "Node %s finished in %.2fs (%s)",
            name,
            time.perf_counter() - started,
            update["status"],
            extra={"analysis_run_id": str(run_id)},
        )
        return update

    node.__name__ = name
    return node


# --- node bodies ---------------------------------------------------------------------------


async def _load_context(deps: GraphDeps, state: AnalysisState) -> dict[str, Any]:
    return await svc.load_context(deps.session_factory, uuid.UUID(state["analysis_run_id"]))


async def _classify(deps: GraphDeps, state: AnalysisState) -> dict[str, Any]:
    run_id = uuid.UUID(state["analysis_run_id"])
    stats = await svc.classify(deps.session_factory, run_id, deps.llm_factory("classifier"))
    update: dict[str, Any] = {"classification_stats": stats}
    if stats.get("batches_failed"):
        # The LLM was unavailable for some batches: those transactions are UNCLASSIFIED, so the
        # case gets the system finding and tier floor 3 (R-12).
        code = "FND_SYS_CLASSIFIER_DEGRADED"
        await svc.record_system_finding(
            deps.session_factory, run_id, code, "classify_transactions", "LLMUnavailable"
        )
        update["system_findings"] = [*state.get("system_findings", []), code]
        update["status"] = "classify_transactions_degraded"
    return update


async def _metrics(deps: GraphDeps, state: AnalysisState) -> dict[str, Any]:
    await svc.metrics(deps.session_factory, uuid.UUID(state["analysis_run_id"]))
    return {"metrics_computed": True}


async def _reconcile(deps: GraphDeps, state: AnalysisState) -> dict[str, Any]:
    count = await svc.reconcile(deps.session_factory, uuid.UUID(state["analysis_run_id"]))
    return {"findings_count": count}


async def _ai_review(deps: GraphDeps, state: AnalysisState) -> dict[str, Any]:
    return {"status": "ai_review_skipped"}  # M10 arrives in Phase 3


async def _evaluate_policy(deps: GraphDeps, state: AnalysisState) -> dict[str, Any]:
    return await svc.evaluate_policy(
        deps.session_factory, uuid.UUID(state["analysis_run_id"]), dict(state)
    )


async def _human_gate(state: AnalysisState) -> dict[str, Any]:
    # Nothing before interrupt(): on resume LangGraph re-runs this node from the top.
    payload = interrupt(
        {
            "analysis_run_id": state["analysis_run_id"],
            "risk_tier": state.get("risk_tier"),
            "message": "Awaiting underwriter decision",
        }
    )
    return {"decision": payload, "status": "decision_received"}


async def _record_decision(deps: GraphDeps, state: AnalysisState) -> dict[str, Any]:
    from app.services.decision_service import DecisionPayload, record_decision

    payload = DecisionPayload.parse(state.get("decision") or {})
    async with deps.session_factory() as db:
        decision = await record_decision(db, uuid.UUID(state["analysis_run_id"]), payload)
    return {"status": "decided", "decision": {**payload.as_dict(), "decision_id": str(decision.id)}}


ANALYSIS_STEPS: tuple[tuple[str, Body, str | None], ...] = (
    ("load_context", _load_context, None),
    ("classify_transactions", _classify, "FND_SYS_CLASSIFIER_DEGRADED"),
    ("compute_metrics", _metrics, "FND_SYS_METRICS_FAILED"),
    ("reconcile", _reconcile, "FND_SYS_RECONCILIATION_FAILED"),
    ("ai_review", _ai_review, "FND_SYS_AI_REVIEW_FAILED"),
    ("evaluate_policy", _evaluate_policy, None),
)
NODE_ORDER = (*(name for name, _, _ in ANALYSIS_STEPS), "human_gate", "record_decision")


def build_graph(deps: GraphDeps | None = None, checkpointer: Any = None):
    """Compile the v2 graph. Production: one per process with the shared checkpointer."""
    deps = deps or GraphDeps()
    builder = StateGraph(AnalysisState)
    for name, body, failure_code in ANALYSIS_STEPS:
        builder.add_node(name, _node(name, body, failure_code, deps))
    builder.add_node("human_gate", _human_gate)
    builder.add_node("record_decision", _node("record_decision", _record_decision, None, deps))

    builder.add_edge(START, NODE_ORDER[0])
    for current, following in zip(NODE_ORDER[:-1], NODE_ORDER[1:], strict=True):
        if current == "human_gate":
            builder.add_edge(current, following)  # the only way into record_decision
            continue
        builder.add_conditional_edges(
            current,
            lambda s, nxt=following: END if s.get("status") == "superseded" else nxt,
            {following: following, END: END},
        )
    builder.add_edge("record_decision", END)
    return builder.compile(checkpointer=checkpointer)


def thread_config(run_id: uuid.UUID | str) -> dict[str, Any]:
    return {"configurable": {"thread_id": str(run_id)}}
