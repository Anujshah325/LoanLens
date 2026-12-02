from unittest.mock import patch, MagicMock, AsyncMock
import pytest
import uuid
from app.services.workflow_service import workflow_orchestration_service

@pytest.mark.asyncio
@patch("app.services.workflow_service.AsyncSessionLocal")
@patch("app.services.workflow_service.get_document_evidence")
@patch("app.services.workflow_service.get_compiled_graph")
async def test_start_success(mock_get_graph, mock_get_doc, mock_session_local):
    mock_db = AsyncMock()
    # Mock context manager
    mock_session_local.return_value.__aenter__.return_value = mock_db
    
    mock_doc = MagicMock()
    mock_doc.structured_data = {"test": "data"}
    mock_get_doc.return_value = mock_doc
    
    mock_graph = MagicMock()
    
    # We need to mock astream to yield a state
    async def mock_astream(*args, **kwargs):
        yield {"some": "state"}
        
    mock_graph.astream = mock_astream
    
    mock_state_snapshot = MagicMock()
    mock_state_snapshot.next = () # Empty tuple means completed
    mock_graph.aget_state = AsyncMock(return_value=mock_state_snapshot)
    
    mock_get_graph.return_value = mock_graph
    
    mock_checkpointer = AsyncMock()
    
    result = await workflow_orchestration_service.start(
        borrower_id="B-01",
        callback_url=None,
        checkpointer=mock_checkpointer
    )
    
    assert result["status"] == "completed"
    assert "thread_id" in result
    assert result["final_state"] == {"some": "state"}


@pytest.mark.asyncio
@patch("app.services.workflow_service.AsyncSessionLocal")
@patch("app.services.workflow_service.get_document_evidence")
async def test_start_no_evidence(mock_get_doc, mock_session_local):
    mock_db = AsyncMock()
    mock_session_local.return_value.__aenter__.return_value = mock_db
    mock_get_doc.return_value = None
    
    mock_checkpointer = AsyncMock()
    
    with pytest.raises(LookupError, match="Document evidence not found"):
        await workflow_orchestration_service.start(
            borrower_id="B-01",
            callback_url=None,
            checkpointer=mock_checkpointer
        )


@pytest.mark.asyncio
@patch("app.services.workflow_service.get_compiled_graph")
async def test_get_pending_proposal_success(mock_get_graph):
    mock_graph = MagicMock()
    
    mock_state_snapshot = MagicMock()
    mock_state_snapshot.next = ("human_gate",) # Not empty means interrupted
    mock_state_snapshot.values = {
        "identified_anomalies": {"a": 1},
        "proposed_diff": {"b": 2},
        "risk_tier": 4
    }
    
    mock_task = MagicMock()
    mock_task.interrupts = [{"msg": "pause"}]
    mock_state_snapshot.tasks = [mock_task]
    
    mock_graph.aget_state = AsyncMock(return_value=mock_state_snapshot)
    mock_get_graph.return_value = mock_graph
    
    mock_checkpointer = AsyncMock()
    
    result = await workflow_orchestration_service.get_pending_proposal(
        thread_id="thread_1",
        checkpointer=mock_checkpointer
    )
    
    assert result["status"] == "pending_review"
    assert result["identified_anomalies"] == {"a": 1}
    assert result["risk_tier"] == 4
    assert result["tasks"][0] == [{"msg": "pause"}]


@pytest.mark.asyncio
@patch("app.services.workflow_service.get_compiled_graph")
async def test_get_pending_proposal_completed(mock_get_graph):
    mock_graph = MagicMock()
    
    mock_state_snapshot = MagicMock()
    mock_state_snapshot.next = () # Empty means completed
    mock_state_snapshot.values = {"final": "state"}
    
    mock_graph.aget_state = AsyncMock(return_value=mock_state_snapshot)
    mock_get_graph.return_value = mock_graph
    
    mock_checkpointer = AsyncMock()
    
    result = await workflow_orchestration_service.get_pending_proposal(
        thread_id="thread_1",
        checkpointer=mock_checkpointer
    )
    
    assert result["status"] == "completed"
    assert result["state"] == {"final": "state"}


@pytest.mark.asyncio
@patch("app.services.workflow_service.append_audit_log")
@patch("app.services.workflow_service.get_compiled_graph")
async def test_resume_success(mock_get_graph, mock_append_log):
    mock_graph = MagicMock()
    
    async def mock_astream(*args, **kwargs):
        yield {"borrower_id": "B-01", "risk_tier": 4, "proposed_diff": {}, "identified_anomalies": {}}
        
    mock_graph.astream = mock_astream
    mock_get_graph.return_value = mock_graph
    
    mock_checkpointer = AsyncMock()
    mock_db = AsyncMock()
    mock_db.add = MagicMock()
    
    result = await workflow_orchestration_service.resume(
        thread_id="thread_1",
        decision="APPROVED",
        comments="looks good",
        reviewer_id="U-01",
        checkpointer=mock_checkpointer,
        db=mock_db
    )
    
    assert result["status"] == "done"
    assert result["audit_action"] == "APPROVED"
    mock_append_log.assert_called_once()
