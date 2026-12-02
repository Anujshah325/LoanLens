"""
Unit tests for the deterministic risk-tiering logic.
Run with: uv run pytest tests/ -v

NOTE: We import only the pure deterministic functions.
The module-level _llm singleton and heavy ML libraries are NOT needed for these tests.
"""
import sys
from unittest.mock import MagicMock

# Patch heavy imports before workflow.py is loaded so tests run in milliseconds.
sys.modules.setdefault("mlflow", MagicMock())
sys.modules.setdefault("langchain_openai", MagicMock())
sys.modules.setdefault("langchain_anthropic", MagicMock())
sys.modules.setdefault("langchain_nvidia_ai_endpoints", MagicMock())

import pytest
from app.services.workflow import run_risk_tiering, HUMAN_REVIEW_TIER_THRESHOLD, route_proposal, execute_state_change, route_document_size
from langgraph.types import Send


def make_state(proposed_diff=None, anomalies=None):
    """Helper to build a minimal AgenticState dict for testing."""
    return {
        "borrower_id": "TEST-001",
        "evidence": {},
        "financial_data": None,
        "identified_anomalies": anomalies,
        "proposed_diff": proposed_diff,
        "risk_tier": None,
        "status": "test",
    }


def make_anomalies(total: int, category: str = "revenue_inflation", severity: str = "LOW"):
    """Builds an IdentifiedAnomalies dict as produced by model_dump()."""
    items = [
        {"transaction_ref": f"TXN-{i}", "date": None, "amount": "50000.00", "flag": "Inflated.", "severity": severity}
        for i in range(total)
    ]
    return {"anomalies_by_category": {category: items}, "total_anomalies": total}


def make_diff(fields: list[str]):
    """Builds a ProposedDiff dict as produced by model_dump()."""
    changes = [
        {"field": f, "current_value": "1000000", "proposed_value": "500000"}
        for f in fields
    ]
    return {"field_changes": changes, "reason": "Test reason."}


class TestRiskTiering:
    # --- Tier 1 ---
    def test_no_anomalies_no_diff_is_tier_1(self):
        state = make_state()
        result = run_risk_tiering(state)
        assert result["risk_tier"] == 1

    # --- Tier 2 ---
    def test_llm_ran_with_zero_anomalies_is_tier_2(self):
        """LLM completed successfully but found nothing — still audit-worthy."""
        state = make_state(anomalies=make_anomalies(0))
        result = run_risk_tiering(state)
        assert result["risk_tier"] == 2

    # --- Tier 3 ---
    def test_anomalies_without_diff_is_tier_3(self):
        state = make_state(anomalies=make_anomalies(3))
        result = run_risk_tiering(state)
        assert result["risk_tier"] == 3

    def test_diff_with_non_credit_field_is_tier_3(self):
        state = make_state(proposed_diff=make_diff(["employment_status"]))
        result = run_risk_tiering(state)
        assert result["risk_tier"] == 3

    # --- Tier 4 ---
    def test_diff_with_revenue_field_is_tier_4(self):
        state = make_state(proposed_diff=make_diff(["monthly_revenue"]))
        result = run_risk_tiering(state)
        assert result["risk_tier"] == 4

    def test_diff_with_credit_field_is_tier_4(self):
        state = make_state(proposed_diff=make_diff(["credit_limit"]))
        result = run_risk_tiering(state)
        assert result["risk_tier"] == 4

    def test_diff_with_debt_field_is_tier_4(self):
        state = make_state(proposed_diff=make_diff(["existing_debt"]))
        result = run_risk_tiering(state)
        assert result["risk_tier"] == 4

    def test_diff_with_income_field_is_tier_4(self):
        state = make_state(proposed_diff=make_diff(["net_income"]))
        result = run_risk_tiering(state)
        assert result["risk_tier"] == 4

    def test_anomalies_plus_revenue_diff_is_tier_4(self):
        """Both anomalies AND revenue diff — should still be tier 4, not 3."""
        state = make_state(
            proposed_diff=make_diff(["monthly_revenue"]),
            anomalies=make_anomalies(3),
        )
        result = run_risk_tiering(state)
        assert result["risk_tier"] == 4

    def test_anomalies_with_critical_severity_is_tier_4(self):
        state = make_state(anomalies=make_anomalies(1, severity="CRITICAL"))
        result = run_risk_tiering(state)
        assert result["risk_tier"] == 4

    def test_anomalies_with_high_severity_is_tier_3(self):
        state = make_state(anomalies=make_anomalies(1, severity="HIGH"))
        result = run_risk_tiering(state)
        assert result["risk_tier"] == 3

    def test_anomalies_with_medium_severity_is_tier_3(self):
        state = make_state(anomalies=make_anomalies(1, severity="MEDIUM"))
        result = run_risk_tiering(state)
        assert result["risk_tier"] == 3

    def test_anomalies_with_low_severity_is_tier_3(self):
        state = make_state(anomalies=make_anomalies(1, severity="LOW"))
        result = run_risk_tiering(state)
        assert result["risk_tier"] == 3

    def test_diff_with_emi_field_is_tier_4(self):
        state = make_state(proposed_diff=make_diff(["new_emi_amount"]))
        result = run_risk_tiering(state)
        assert result["risk_tier"] == 4

    def test_diff_with_loan_field_is_tier_4(self):
        state = make_state(proposed_diff=make_diff(["personal_loan_amount"]))
        result = run_risk_tiering(state)
        assert result["risk_tier"] == 4

    def test_empty_field_changes_does_not_elevate_tier(self):
        diff = {"field_changes": [], "reason": "No changes"}
        state = make_state(proposed_diff=diff)
        result = run_risk_tiering(state)
        assert result["risk_tier"] == 1

    def test_multiple_anomalies_with_mixed_severities_takes_highest(self):
        anomalies = {
            "anomalies_by_category": {
                "cat1": [{"severity": "LOW"}],
                "cat2": [{"severity": "CRITICAL"}],
                "cat3": [{"severity": "HIGH"}]
            },
            "total_anomalies": 3
        }
        state = make_state(anomalies=anomalies)
        result = run_risk_tiering(state)
        assert result["risk_tier"] == 4

    def test_multiple_field_changes_with_one_keyword_is_tier_4(self):
        state = make_state(proposed_diff=make_diff(["employment_status", "monthly_revenue"]))
        result = run_risk_tiering(state)
        assert result["risk_tier"] == 4

    def test_diff_with_uppercase_keyword_is_tier_4(self):
        state = make_state(proposed_diff=make_diff(["MONTHLY_REVENUE"]))
        result = run_risk_tiering(state)
        assert result["risk_tier"] == 4

    def test_diff_with_missing_field_key_does_not_crash(self):
        diff = {"field_changes": [{"current_value": "1", "proposed_value": "2"}], "reason": "No field key"}
        state = make_state(proposed_diff=diff)
        result = run_risk_tiering(state)
        # Should be tier 3 because there are field changes, but no keywords found
        assert result["risk_tier"] == 3

    # --- Routing threshold ---
    def test_human_review_threshold_is_3(self):
        assert HUMAN_REVIEW_TIER_THRESHOLD == 3

    def test_tier_4_triggers_human_review(self):
        assert 4 >= HUMAN_REVIEW_TIER_THRESHOLD

    def test_tier_3_triggers_human_review(self):
        assert 3 >= HUMAN_REVIEW_TIER_THRESHOLD

    def test_tier_2_does_not_trigger_human_review(self):
        assert 2 < HUMAN_REVIEW_TIER_THRESHOLD

    def test_tier_1_does_not_trigger_human_review(self):
        assert 1 < HUMAN_REVIEW_TIER_THRESHOLD

    # --- Status field ---
    def test_status_is_risk_evaluated(self):
        state = make_state()
        result = run_risk_tiering(state)
        assert result["status"] == "risk_evaluated"


class TestRouteProposal:
    def test_route_human_gate_for_tier_4(self):
        state = make_state()
        state["risk_tier"] = 4
        assert route_proposal(state) == "human_gate"

    def test_route_human_gate_for_tier_3(self):
        state = make_state()
        state["risk_tier"] = 3
        assert route_proposal(state) == "human_gate"

    def test_route_human_gate_for_tier_2(self):
        state = make_state()
        state["risk_tier"] = 2
        assert route_proposal(state) == "human_gate"

    def test_route_human_gate_for_tier_1(self):
        state = make_state()
        state["risk_tier"] = 1
        assert route_proposal(state) == "human_gate"


class TestExecuteStateChange:
    def test_human_rejected_aborts_execution(self):
        state = make_state()
        state["status"] = "human_rejected"
        result = execute_state_change(state)
        assert result["status"] == "execution_aborted"

    def test_no_diff_skips_execution(self):
        state = make_state(proposed_diff=None)
        result = execute_state_change(state)
        assert result["status"] == "execution_skipped_no_diff"

    def test_empty_field_changes_skips_execution(self):
        state = make_state(proposed_diff={"field_changes": []})
        result = execute_state_change(state)
        assert result["status"] == "execution_skipped_no_diff"

    def test_valid_field_changes_completes_execution(self):
        state = make_state(proposed_diff=make_diff(["employment_status"]))
        result = execute_state_change(state)
        assert result["status"] == "execution_completed"


class TestRouteDocumentSize:
    def test_missing_evidence_routes_to_risk_tiering(self):
        state = make_state()
        state["financial_data"] = None
        result = route_document_size(state)
        assert result == "risk_tiering"

    def test_small_document_routes_to_cross_examiner(self):
        state = make_state()
        state["financial_data"] = {
            "document_id": "doc_123",
            "source_file": "dummy.pdf",
            "extracted_entities": {"is_large_doc": False}
        }
        result = route_document_size(state)
        assert result == "cross_examiner"

    def test_large_document_routes_to_map_cross_examiner(self):
        state = make_state()
        state["financial_data"] = {
            "document_id": "doc_123",
            "source_file": "dummy.pdf",
            "extracted_entities": {
                "is_large_doc": True,
                "chunks": ["chunk1.json", "chunk2.json"]
            }
        }
        result = route_document_size(state)
        
        assert isinstance(result, list)
        assert len(result) == 2
        assert isinstance(result[0], Send)
        assert result[0].node == "map_cross_examiner"
        assert result[0].arg == {"chunk_path": "chunk1.json", "document_id": "doc_123"}
        assert result[1].arg == {"chunk_path": "chunk2.json", "document_id": "doc_123"}
