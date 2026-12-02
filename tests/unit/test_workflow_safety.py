"""Workflow safety tests with MemorySaver (M12, P0-05: D-012, D-022, BUG-05, BUG-07)."""

import sys
from unittest.mock import MagicMock, patch

import pytest
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command

sys.modules.setdefault("mlflow", MagicMock())
sys.modules.setdefault("langchain_openai", MagicMock())
sys.modules.setdefault("langchain_anthropic", MagicMock())
sys.modules.setdefault("langchain_nvidia_ai_endpoints", MagicMock())

from app.models.schemas import IdentifiedAnomalies, ProposedDiff  # noqa: E402
from app.services.workflow import builder  # noqa: E402


def _valid_evidence() -> dict:
    return {
        "document_id": "doc-123",
        "source_file": "statement.pdf",
        "total_revenue": "500000.00",
        "total_expenses": "300000.00",
        "extracted_entities": {"full_markdown": "Sample statement", "is_large_doc": False},
    }


def _compile_with_memory():
    return builder.compile(checkpointer=MemorySaver())


@pytest.mark.asyncio
async def test_clean_run_still_pauses_at_human_gate_and_resumes():
    graph = _compile_with_memory()
    config = {"configurable": {"thread_id": "clean-tier2-thread"}}

    mock_llm = MagicMock()
    mock_structured_anom = MagicMock()
    mock_structured_anom.invoke.return_value = IdentifiedAnomalies(
        anomalies_by_category={}, total_anomalies=0
    )
    mock_structured_diff = MagicMock()
    mock_structured_diff.invoke.return_value = ProposedDiff(
        field_changes=[], reason="All figures verified."
    )
    mock_llm.with_structured_output.side_effect = [mock_structured_anom, mock_structured_diff]

    with patch("app.services.workflow._get_llm", return_value=mock_llm):
        async for _ in graph.astream(
            {"evidence": _valid_evidence(), "borrower_id": "B-CLEAN"},
            config,
            stream_mode="values",
        ):
            pass

    snapshot = await graph.aget_state(config)
    assert snapshot.next == ("human_gate",)
    assert snapshot.values["risk_tier"] == 2
    assert any(t.interrupts for t in snapshot.tasks)

    # Resume APPROVED
    final_state = None
    async for state in graph.astream(
        Command(resume={"approved": True, "comments": "Verified clean."}),
        config,
        stream_mode="values",
    ):
        final_state = state

    after = await graph.aget_state(config)
    assert after.next == ()
    assert final_state["status"] == "execution_skipped_no_diff"


@pytest.mark.asyncio
async def test_llm_failure_pauses_at_human_gate_with_tier_ge_3_and_reject_resumes():
    graph = _compile_with_memory()
    config = {"configurable": {"thread_id": "llm-fail-thread"}}

    mock_llm = MagicMock()
    mock_structured_anom = MagicMock()
    mock_structured_anom.invoke.side_effect = RuntimeError("upstream 503")
    mock_structured_diff = MagicMock()
    mock_structured_diff.invoke.return_value = ProposedDiff(
        field_changes=[], reason="Fallback."
    )
    mock_llm.with_structured_output.side_effect = [mock_structured_anom, mock_structured_diff]

    with patch("app.services.workflow._get_llm", return_value=mock_llm):
        async for _ in graph.astream(
            {"evidence": _valid_evidence(), "borrower_id": "B-FAIL"},
            config,
            stream_mode="values",
        ):
            pass

    snapshot = await graph.aget_state(config)
    assert snapshot.next == ("human_gate",)
    assert snapshot.values["risk_tier"] >= 3
    assert "SYSTEM" in snapshot.values["identified_anomalies"]["anomalies_by_category"]

    # Resume REJECTED
    final_state = None
    async for state in graph.astream(
        Command(resume={"approved": False, "comments": "LLM failed; hold."}),
        config,
        stream_mode="values",
    ):
        final_state = state

    after = await graph.aget_state(config)
    assert after.next == ()
    assert final_state["status"] == "execution_aborted"


@pytest.mark.asyncio
async def test_validation_failure_routes_safely_to_human_gate_with_tier_ge_3():
    graph = _compile_with_memory()
    config = {"configurable": {"thread_id": "validation-fail-thread"}}

    async for _ in graph.astream(
        {"evidence": {"document_id": "only-id-missing-source"}, "borrower_id": "B-BAD"},
        config,
        stream_mode="values",
    ):
        pass

    snapshot = await graph.aget_state(config)
    assert snapshot.next == ("human_gate",)
    assert snapshot.values["risk_tier"] >= 3
    assert "SYSTEM" in snapshot.values["identified_anomalies"]["anomalies_by_category"]
