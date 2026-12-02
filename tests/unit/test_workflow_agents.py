import json
from unittest.mock import patch, MagicMock, mock_open

import pytest

# Patch MLflow and heavy LangChain imports before loading workflow
import sys
sys.modules.setdefault("mlflow", MagicMock())
sys.modules.setdefault("langchain_openai", MagicMock())
sys.modules.setdefault("langchain_anthropic", MagicMock())
sys.modules.setdefault("langchain_nvidia_ai_endpoints", MagicMock())

from app.services.workflow import (
    validate_evidence,
    run_cross_examiner,
    map_cross_examiner,
    reduce_cross_reference,
    run_proposal_generator,
    human_review,
)
from app.models.schemas import FinancialEvidence, IdentifiedAnomalies, ProposedDiff, ChunkAnomalies


def test_validate_evidence_success():
    state = {
        "evidence": {
            "document_id": "123",
            "source_file": "file.pdf",
            "extracted_entities": {},
        },
        "borrower_id": "B-01"
    }
    result = validate_evidence(state)
    assert result["status"] == "evidence_validated"
    assert "financial_data" in result
    assert result["financial_data"]["document_id"] == "123"


def test_validate_evidence_failure():
    state = {
        "evidence": {"document_id": "123"},  # missing source_file
        "borrower_id": "B-01"
    }
    result = validate_evidence(state)
    assert result["status"].startswith("validation_error")


@patch("app.services.workflow._get_llm")
def test_run_cross_examiner_success(mock_get_llm):
    mock_llm = MagicMock()
    mock_structured = MagicMock()
    mock_llm.with_structured_output.return_value = mock_structured
    
    expected_result = IdentifiedAnomalies(anomalies_by_category={}, total_anomalies=0)
    mock_structured.invoke.return_value = expected_result
    
    mock_get_llm.return_value = mock_llm
    
    state = {
        "financial_data": {
            "document_id": "123",
            "source_file": "file.pdf",
            "extracted_entities": {"full_markdown": "test"}
        },
        "borrower_id": "B-01"
    }
    
    result = run_cross_examiner(state)
    assert result["status"] == "anomalies_flagged"
    assert result["identified_anomalies"] == expected_result.model_dump()
    mock_structured.invoke.assert_called_once()


@patch("app.services.workflow._get_llm")
def test_run_cross_examiner_llm_error(mock_get_llm):
    mock_llm = MagicMock()
    mock_structured = MagicMock()
    mock_llm.with_structured_output.return_value = mock_structured
    
    mock_structured.invoke.side_effect = Exception("API limit exceeded")
    mock_get_llm.return_value = mock_llm
    
    state = {
        "financial_data": {
            "document_id": "123",
            "source_file": "file.pdf",
            "extracted_entities": {"full_markdown": "test"}
        },
        "borrower_id": "B-01"
    }
    
    result = run_cross_examiner(state)
    assert result["status"].startswith("llm_error")
    assert result["identified_anomalies"]["total_anomalies"] == 1
    assert "SYSTEM" in result["identified_anomalies"]["anomalies_by_category"]


@patch("app.services.workflow._get_llm")
def test_map_cross_examiner_success(mock_get_llm):
    mock_llm = MagicMock()
    mock_structured = MagicMock()
    mock_llm.with_structured_output.return_value = mock_structured
    
    expected_result = ChunkAnomalies(chunk_index=1, anomalies=[])
    mock_structured.invoke.return_value = expected_result
    
    mock_get_llm.return_value = mock_llm
    
    chunk_data = {"chunk_index": 1, "section_title": "Test", "text": "Content"}
    
    with patch("builtins.open", mock_open(read_data=json.dumps(chunk_data))):
        result = map_cross_examiner({"chunk_path": "dummy.json", "document_id": "123"})
        
    assert "chunk_anomalies" in result
    assert result["chunk_anomalies"][0] == expected_result.model_dump()
    mock_structured.invoke.assert_called_once()


@patch("app.services.workflow._get_llm")
def test_reduce_cross_reference_success(mock_get_llm):
    mock_llm = MagicMock()
    mock_structured = MagicMock()
    mock_llm.with_structured_output.return_value = mock_structured
    
    expected_result = IdentifiedAnomalies(anomalies_by_category={"test": []}, total_anomalies=1)
    mock_structured.invoke.return_value = expected_result
    
    mock_get_llm.return_value = mock_llm
    
    state = {
        "chunk_anomalies": [{"chunk_index": 1, "anomalies": []}]
    }
    
    result = reduce_cross_reference(state)
    assert result["status"] == "anomalies_flagged"
    assert result["identified_anomalies"] == expected_result.model_dump()
    mock_structured.invoke.assert_called_once()


@patch("app.services.workflow._get_llm")
def test_run_proposal_generator_success(mock_get_llm):
    mock_llm = MagicMock()
    mock_structured = MagicMock()
    mock_llm.with_structured_output.return_value = mock_structured
    
    expected_result = ProposedDiff(field_changes=[], reason="Test reason")
    mock_structured.invoke.return_value = expected_result
    
    mock_get_llm.return_value = mock_llm
    
    state = {
        "financial_data": {
            "document_id": "123",
            "source_file": "file.pdf",
            "extracted_entities": {"full_markdown": "test"}
        },
        "identified_anomalies": {"total_anomalies": 0},
        "borrower_id": "B-01"
    }
    
    result = run_proposal_generator(state)
    assert result["status"] == "proposal_generated"
    assert result["proposed_diff"] == expected_result.model_dump()
    mock_structured.invoke.assert_called_once()


@patch("app.services.workflow.interrupt")
def test_human_review_approved(mock_interrupt):
    mock_interrupt.return_value = {"decision": "APPROVED", "approved": True}
    
    state = {
        "risk_tier": 4,
        "identified_anomalies": {},
        "proposed_diff": {}
    }
    
    result = human_review(state)
    assert result["status"] == "human_approved"
    mock_interrupt.assert_called_once()


@patch("app.services.workflow.interrupt")
def test_human_review_rejected(mock_interrupt):
    mock_interrupt.return_value = {"decision": "REJECTED", "approved": False}
    
    state = {
        "risk_tier": 4,
        "identified_anomalies": {},
        "proposed_diff": {}
    }
    
    result = human_review(state)
    assert result["status"] == "human_rejected"
    mock_interrupt.assert_called_once()
