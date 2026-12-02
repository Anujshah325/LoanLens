"""
Unit tests for Pydantic schema validation.
Run with: uv run pytest tests/ -v

These tests validate the v3 schemas (IdentifiedAnomalies with grouped categories,
ProposedDiff with field_changes list) introduced in prompt version v3.0.0.
"""
import pytest
from decimal import Decimal
from pydantic import ValidationError
from app.models.schemas import (
    AnomalyItem,
    FinancialEvidence,
    FieldChange,
    IdentifiedAnomalies,
    ProposedDiff,
    WorkflowStartRequest,
    WorkflowResumeRequest,
)


# ---------------------------------------------------------------------------
# FinancialEvidence
# ---------------------------------------------------------------------------

class TestFinancialEvidence:
    def test_valid_minimal_evidence(self):
        evidence = FinancialEvidence(
            document_id="DOC-001",
            source_file="statement.pdf",
            extracted_entities={},
        )
        assert evidence.document_id == "DOC-001"
        assert evidence.total_revenue is None

    def test_revenue_is_decimal_not_float(self):
        evidence = FinancialEvidence(
            document_id="DOC-001",
            source_file="statement.pdf",
            extracted_entities={},
            total_revenue=Decimal("1500000.00"),
        )
        assert isinstance(evidence.total_revenue, Decimal)

    def test_missing_required_fields_raises(self):
        with pytest.raises(ValidationError):
            FinancialEvidence(document_id="DOC-001")  # source_file missing


# ---------------------------------------------------------------------------
# IdentifiedAnomalies (v3 — grouped by category)
# ---------------------------------------------------------------------------

class TestIdentifiedAnomalies:
    def _make_item(self, ref="TXN-001", amount="50000.00", flag="Owner capital, not revenue."):
        return AnomalyItem(
            transaction_ref=ref, 
            amount=amount, 
            flag=flag,
            severity="HIGH",
            confidence_score=0.9,
            possible_root_cause="Personal funds transferred to business account."
        )

    def test_empty_categories_valid(self):
        result = IdentifiedAnomalies(anomalies_by_category={}, total_anomalies=0)
        assert result.total_anomalies == 0
        assert result.anomalies_by_category == {}

    def test_single_category_populated(self):
        item = self._make_item()
        result = IdentifiedAnomalies(
            anomalies_by_category={"revenue_inflation": [item]},
            total_anomalies=1,
        )
        assert result.total_anomalies == 1
        assert len(result.anomalies_by_category["revenue_inflation"]) == 1

    def test_multiple_categories(self):
        result = IdentifiedAnomalies(
            anomalies_by_category={
                "revenue_inflation": [self._make_item("NEFT-RAJESH")],
                "undeclared_debt": [self._make_item("ACH-BAJAJ-EMI")],
            },
            total_anomalies=2,
        )
        assert len(result.anomalies_by_category) == 2
        assert result.total_anomalies == 2

    def test_model_dump_is_json_serialisable(self):
        import json
        result = IdentifiedAnomalies(
            anomalies_by_category={"revenue_inflation": [self._make_item()]},
            total_anomalies=1,
        )
        dumped = result.model_dump()
        # Should not raise
        json.dumps(dumped)

    def test_missing_total_anomalies_raises(self):
        with pytest.raises(ValidationError):
            IdentifiedAnomalies(anomalies_by_category={})

    def test_anomaly_item_flag_is_required(self):
        with pytest.raises(ValidationError):
            AnomalyItem(transaction_ref="TXN", amount="100")


# ---------------------------------------------------------------------------
# ProposedDiff (v3 — field_changes list + two-sentence reason)
# ---------------------------------------------------------------------------

class TestProposedDiff:
    def _make_change(self, field="monthly_revenue", current="1500000", proposed="550000"):
        return FieldChange(field=field, current_value=current, proposed_value=proposed)

    def test_valid_proposed_diff(self):
        diff = ProposedDiff(
            field_changes=[self._make_change()],
            reason="Revenue overstated by ₹9,50,000 due to non-operating inflows. Corrected to ₹5,50,000.",
        )
        assert len(diff.field_changes) == 1
        assert diff.field_changes[0].field == "monthly_revenue"

    def test_empty_field_changes_valid(self):
        diff = ProposedDiff(field_changes=[], reason="No corrections required.")
        assert diff.field_changes == []

    def test_model_dump_structure(self):
        diff = ProposedDiff(
            field_changes=[self._make_change()],
            reason="Test reason.",
        )
        dumped = diff.model_dump()
        assert "field_changes" in dumped
        assert "reason" in dumped
        assert isinstance(dumped["field_changes"], list)
        assert dumped["field_changes"][0]["field"] == "monthly_revenue"

    def test_missing_reason_raises(self):
        with pytest.raises(ValidationError):
            ProposedDiff(field_changes=[])

    def test_missing_field_changes_raises(self):
        with pytest.raises(ValidationError):
            ProposedDiff(reason="Some reason.")


# ---------------------------------------------------------------------------
# Workflow API Schemas
# ---------------------------------------------------------------------------

class TestWorkflowSchemas:
    def test_workflow_start_requires_borrower_id(self):
        with pytest.raises(ValidationError):
            WorkflowStartRequest()

    def test_workflow_start_valid(self):
        req = WorkflowStartRequest(borrower_id="BORROWER-123")
        assert req.borrower_id == "BORROWER-123"

    def test_workflow_resume_defaults_comments_to_none(self):
        req = WorkflowResumeRequest(decision="APPROVED")
        assert req.comments is None

    def test_workflow_resume_valid_approved(self):
        req = WorkflowResumeRequest(decision="APPROVED", comments="Looks good.")
        assert req.decision == "APPROVED"

    def test_workflow_resume_valid_rejected(self):
        req = WorkflowResumeRequest(decision="REJECTED", comments="Figures don't add up.")
        assert req.decision == "REJECTED"
