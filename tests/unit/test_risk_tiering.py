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
from app.services.workflow import run_risk_tiering, HUMAN_REVIEW_TIER_THRESHOLD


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


def make_anomalies(total: int, category: str = "revenue_inflation"):
    """Builds an IdentifiedAnomalies dict as produced by model_dump()."""
    items = [
        {"transaction_ref": f"TXN-{i}", "date": None, "amount": "50000.00", "flag": "Inflated."}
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
