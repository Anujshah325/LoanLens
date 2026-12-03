"""Unit tests for workflow v2 (M12, P1-11) with the analysis service stubbed: graph structure,
node wrapper behaviour, interrupt/resume, decision payload validation and task retries."""

import uuid
from unittest.mock import patch

import pytest
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command

from app.core.errors import ValidationFailedError
from app.services import analysis_graph, analysis_service
from app.services.analysis_graph import GraphDeps, build_graph, initial_state, thread_config
from app.services.decision_service import DecisionPayload

RUN = uuid.uuid4()


class FakeService:
    """Records which node bodies ran; statuses and failures are configurable."""

    def __init__(self, statuses=None, fail=(), tier=2, batches_failed=0):
        self.calls: list[str] = []
        self.system: list[tuple[str, str, str]] = []
        self.statuses = statuses or {}
        self.fail = set(fail)
        self.tier = tier
        self.batches_failed = batches_failed

    def install(self, monkeypatch):
        async def run_status(factory, run_id):
            return self.statuses.get(len(self.calls), "RUNNING")

        def body(name, result):
            async def fn(*args, **kwargs):
                self.calls.append(name)
                if name in self.fail:
                    raise RuntimeError("boom")
                return result

            return fn

        async def record_system_finding(factory, run_id, code, node, error):
            self.system.append((code, node, error))

        monkeypatch.setattr(analysis_service, "run_status", run_status)
        monkeypatch.setattr(analysis_service, "record_system_finding", record_system_finding)
        monkeypatch.setattr(
            analysis_service,
            "load_context",
            body("load_context", {"application_id": "a", "submission_id": "s"}),
        )
        monkeypatch.setattr(
            analysis_service, "classify", body("classify", {"batches_failed": self.batches_failed})
        )
        monkeypatch.setattr(analysis_service, "metrics", body("metrics", None))
        monkeypatch.setattr(analysis_service, "reconcile", body("reconcile", 7))
        monkeypatch.setattr(
            analysis_service,
            "evaluate_policy",
            body("evaluate_policy", {"risk_tier": self.tier, "tier_reasons": []}),
        )
        return self


def _graph():
    return build_graph(
        GraphDeps(session_factory=object, llm_factory=lambda p: None), checkpointer=MemorySaver()
    )


def test_record_decision_is_only_reachable_through_the_human_gate():
    edges = {(e.source, e.target) for e in _graph().get_graph().edges}
    into_decision = {s for s, t in edges if t == "record_decision"}
    assert into_decision == {"human_gate"}
    assert ("human_gate", "__end__") not in edges  # the gate cannot be skipped to the end
    order = analysis_graph.NODE_ORDER
    for a, b in zip(order, order[1:], strict=False):
        assert (a, b) in edges


@pytest.mark.asyncio
async def test_happy_path_pauses_at_the_human_gate(monkeypatch):
    fake = FakeService().install(monkeypatch)
    graph = _graph()
    state = await graph.ainvoke(initial_state(RUN), thread_config(RUN))
    snapshot = await graph.aget_state(thread_config(RUN))
    assert snapshot.next == ("human_gate",)
    assert fake.calls == ["load_context", "classify", "metrics", "reconcile", "evaluate_policy"]
    assert state["risk_tier"] == 2 and state["findings_count"] == 7
    assert state["metrics_computed"] is True and state["system_findings"] == []
    interrupt = snapshot.tasks[0].interrupts[0].value
    assert interrupt == {
        "analysis_run_id": str(RUN),
        "risk_tier": 2,
        "message": "Awaiting underwriter decision",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failing", "code"),
    [
        ("classify", "FND_SYS_CLASSIFIER_DEGRADED"),
        ("metrics", "FND_SYS_METRICS_FAILED"),
        ("reconcile", "FND_SYS_RECONCILIATION_FAILED"),
    ],
)
async def test_failed_analysis_node_records_system_finding_and_continues(
    monkeypatch, failing, code
):
    fake = FakeService(fail={failing}).install(monkeypatch)
    graph = _graph()
    state = await graph.ainvoke(initial_state(RUN), thread_config(RUN))
    assert (await graph.aget_state(thread_config(RUN))).next == ("human_gate",)
    assert state["system_findings"] == [code]
    assert fake.system[0][0] == code and fake.system[0][2] == "RuntimeError"
    assert "evaluate_policy" in fake.calls


@pytest.mark.asyncio
async def test_degraded_classification_without_an_exception_is_a_system_finding(monkeypatch):
    fake = FakeService(batches_failed=2).install(monkeypatch)
    state = await _graph().ainvoke(initial_state(RUN), thread_config(RUN))
    assert state["system_findings"] == ["FND_SYS_CLASSIFIER_DEGRADED"]
    assert fake.system == [
        ("FND_SYS_CLASSIFIER_DEGRADED", "classify_transactions", "LLMUnavailable")
    ]


@pytest.mark.asyncio
async def test_infrastructure_nodes_raise_instead_of_continuing(monkeypatch):
    FakeService(fail={"load_context"}).install(monkeypatch)
    with pytest.raises(RuntimeError):
        await _graph().ainvoke(initial_state(RUN), thread_config(RUN))


@pytest.mark.asyncio
async def test_superseded_run_ends_before_the_next_node(monkeypatch):
    # After two node bodies have run, the run is reported SUPERSEDED.
    fake = FakeService(statuses={2: "SUPERSEDED"}).install(monkeypatch)
    graph = _graph()
    state = await graph.ainvoke(initial_state(RUN), thread_config(RUN))
    assert fake.calls == ["load_context", "classify"]
    assert state["status"] == "superseded"
    assert (await graph.aget_state(thread_config(RUN))).next == ()


@pytest.mark.asyncio
async def test_resume_runs_record_decision_with_the_payload(monkeypatch):
    FakeService().install(monkeypatch)
    graph = _graph()
    await graph.ainvoke(initial_state(RUN), thread_config(RUN))
    seen = {}

    async def fake_record(db, run_id, payload):
        seen["payload"] = payload
        return type("D", (), {"id": uuid.uuid4()})()

    class Session:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *a):
            return False

    graph = build_graph(
        GraphDeps(session_factory=Session, llm_factory=lambda p: None),
        checkpointer=graph.checkpointer,
    )
    reviewer = uuid.uuid4()
    with patch("app.services.decision_service.record_decision", fake_record):
        state = await graph.ainvoke(
            Command(resume={"decision": "approved", "reviewer_id": str(reviewer)}),
            thread_config(RUN),
        )
    assert state["status"] == "decided" and state["decision"]["decision"] == "APPROVED"
    assert seen["payload"].reviewer_id == reviewer
    assert (await graph.aget_state(thread_config(RUN))).next == ()


@pytest.mark.parametrize(
    "raw",
    [
        {"decision": "MAYBE", "reviewer_id": str(uuid.uuid4())},
        {"decision": "APPROVED", "reviewer_id": "nope"},
        {"decision": "APPROVED", "reviewer_id": str(uuid.uuid4()), "comments": "x" * 2001},
        "not a dict",
    ],
)
def test_decision_payload_validation(raw):
    with pytest.raises(ValidationFailedError):
        DecisionPayload.parse(raw)


def test_decision_payload_trims_comments():
    p = DecisionPayload.parse({"decision": "rejected", "reviewer_id": str(RUN), "comments": "   "})
    assert p.comments is None and str(p.decision) == "REJECTED"


# --- Celery task retries -------------------------------------------------------------------


def test_run_analysis_retries_continue_the_same_run_then_fail_it():
    from app.tasks import workflow as task_mod

    task = task_mod.run_analysis
    run_id = uuid.uuid4()
    sub = str(uuid.uuid4())

    class _Retry(Exception):
        pass

    def boom(coro):
        coro.close()
        raise ConnectionError("db down")

    task.push_request(retries=1)
    try:
        with (
            patch.object(task_mod, "run_async", side_effect=boom),
            patch.object(task, "retry", side_effect=_Retry) as retry,
        ):
            with pytest.raises(_Retry):
                task.run(sub, str(run_id))
        assert retry.call_args.kwargs["kwargs"] == {"submission_id": sub, "run_id": str(run_id)}
        assert retry.call_args.kwargs["countdown"] == task_mod.RETRY_COUNTDOWNS[1]
    finally:
        task.pop_request()

    calls = []

    def final(coro):
        calls.append(coro.cr_code.co_name)
        coro.close()
        if len(calls) == 1:
            raise ConnectionError("still down")
        return True

    task.push_request(retries=len(task_mod.RETRY_COUNTDOWNS))
    try:
        with patch.object(task_mod, "run_async", side_effect=final):
            result = task.run(sub, str(run_id))
    finally:
        task.pop_request()
    assert result == {"analysis_run_id": str(run_id), "outcome": "failed"}
    assert calls == ["_go", "fail_run"]


def test_resume_rejections_are_not_retried():
    from app.core.errors import ForbiddenError
    from app.tasks import workflow as task_mod

    def forbidden(coro):
        coro.close()
        raise ForbiddenError("creator")

    task = task_mod.resume_analysis
    task.push_request(retries=0)
    try:
        with (
            patch.object(task_mod, "run_async", side_effect=forbidden),
            patch.object(task, "retry") as retry,
        ):
            out = task.run(str(RUN), {"decision": "APPROVED"})
    finally:
        task.pop_request()
    retry.assert_not_called()
    assert out["outcome"] == "rejected:ERR_FORBIDDEN"
