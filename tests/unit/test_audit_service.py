from unittest.mock import patch, MagicMock, AsyncMock
import pytest
from app.services.audit_service import AuditService, GENESIS_HASH

class MockAuditRecord:
    def __init__(self, seq, thread_id, action, decision, reviewer, prev_hash, self_hash):
        self.seq = seq
        self.workflow_thread_id = thread_id
        self.action_type = action
        self.human_decision = decision
        self.human_reviewer_id = reviewer
        self.prev_hash = prev_hash
        self.self_hash = self_hash
        
        # Additional required fields for get_ledger
        self.proposed_diff = {}
        self.ai_reasoning = ""
        self.executed_at = "2023-01-01"

@pytest.mark.asyncio
@patch("app.services.audit_service.get_audit_ledger")
async def test_get_ledger(mock_get_ledger):
    mock_db = AsyncMock()
    mock_get_ledger.return_value = [
        MockAuditRecord(1, "thread_1", "PROPOSAL_REVIEW", "APPROVED", "reviewer_1", GENESIS_HASH, "hash1"),
    ]
    
    result = await AuditService.get_ledger(borrower_id="B-01", db=mock_db)
    assert result["borrower_id"] == "B-01"
    assert len(result["ledger_entries"]) == 1
    assert result["ledger_entries"][0]["seq"] == 1
    assert result["ledger_entries"][0]["self_hash"] == "hash1"

@pytest.mark.asyncio
@patch("app.services.audit_service.get_audit_ledger")
async def test_verify_chain_success(mock_get_ledger):
    import hashlib
    # Compute correct hashes
    raw1 = "thread_1" + "PROPOSAL_REVIEW" + "reviewer_1" + "APPROVED" + GENESIS_HASH
    hash1 = hashlib.sha256(raw1.encode()).hexdigest()
    
    raw2 = "thread_1" + "PROPOSAL_REVIEW" + "reviewer_1" + "APPROVED" + hash1
    hash2 = hashlib.sha256(raw2.encode()).hexdigest()
    
    mock_db = AsyncMock()
    mock_get_ledger.return_value = [
        MockAuditRecord(1, "thread_1", "PROPOSAL_REVIEW", "APPROVED", "reviewer_1", GENESIS_HASH, hash1),
        MockAuditRecord(2, "thread_1", "PROPOSAL_REVIEW", "APPROVED", "reviewer_1", hash1, hash2),
    ]
    
    result = await AuditService.verify_chain(borrower_id="B-01", db=mock_db)
    assert result["borrower_id"] == "B-01"
    assert result["chain_intact"] is True
    assert result["records_checked"] == 2
    assert all(r["hash_ok"] for r in result["verification"])
    assert all(r["chain_ok"] for r in result["verification"])

@pytest.mark.asyncio
@patch("app.services.audit_service.get_audit_ledger")
async def test_verify_chain_tampered(mock_get_ledger):
    import hashlib
    raw1 = "thread_1" + "PROPOSAL_REVIEW" + "reviewer_1" + "APPROVED" + GENESIS_HASH
    hash1 = hashlib.sha256(raw1.encode()).hexdigest()
    
    mock_db = AsyncMock()
    # Tampered self_hash
    mock_get_ledger.return_value = [
        MockAuditRecord(1, "thread_1", "PROPOSAL_REVIEW", "APPROVED", "reviewer_1", GENESIS_HASH, "TAMPERED_HASH"),
    ]
    
    result = await AuditService.verify_chain(borrower_id="B-01", db=mock_db)
    assert result["chain_intact"] is False
    assert result["verification"][0]["hash_ok"] is False

@pytest.mark.asyncio
@patch("app.services.audit_service.get_audit_ledger")
async def test_verify_chain_empty_ledger_raises(mock_get_ledger):
    mock_db = AsyncMock()
    mock_get_ledger.return_value = []
    
    with pytest.raises(LookupError, match="No audit records found"):
        await AuditService.verify_chain(borrower_id="B-01", db=mock_db)
