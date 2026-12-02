import pytest
import uuid
from unittest.mock import patch, MagicMock, AsyncMock
from app.core.database import (
    save_document_evidence,
    append_audit_log,
    get_document_evidence,
    get_audit_ledger,
    DocumentEvidence,
    StrictAuditLedger
)

@pytest.mark.asyncio
async def test_save_document_evidence_new():
    mock_session = AsyncMock()
    mock_session.add = MagicMock()
    mock_result = MagicMock()
    mock_result.scalar_one_or_none.return_value = None
    mock_session.execute = AsyncMock(return_value=mock_result)
    
    result = await save_document_evidence(
        session=mock_session,
        borrower_id="B-01",
        document_type="BANK_STATEMENT",
        file_path="local.pdf",
        structured_data={"a": 1}
    )
    
    assert isinstance(result, DocumentEvidence)
    assert result.borrower_id == "B-01"
    assert result.document_type == "BANK_STATEMENT"
    assert result.file_path == "local.pdf"
    assert result.structured_data == {"a": 1}
    mock_session.add.assert_called_once()
    mock_session.commit.assert_called_once()
    mock_session.refresh.assert_called_once()

@pytest.mark.asyncio
async def test_save_document_evidence_update():
    mock_session = AsyncMock()
    mock_session.add = MagicMock()
    existing_doc = DocumentEvidence(id=uuid.uuid4(), borrower_id="B-01", document_type="BANK_STATEMENT")
    mock_result = MagicMock()
    mock_result.scalar_one_or_none.return_value = existing_doc
    mock_session.execute = AsyncMock(return_value=mock_result)
    
    result = await save_document_evidence(
        session=mock_session,
        borrower_id="B-01",
        document_type="BANK_STATEMENT",
        file_path="updated.pdf",
        structured_data={"b": 2},
        doc_id=existing_doc.id
    )
    
    assert result.file_path == "updated.pdf"
    assert result.structured_data == {"b": 2}
    mock_session.add.assert_not_called()
    mock_session.commit.assert_called_once()
    mock_session.refresh.assert_called_once()

@pytest.mark.asyncio
async def test_append_audit_log():
    mock_session = AsyncMock()
    mock_session.add = MagicMock()
    data = {
        "workflow_thread_id": "thread-1",
        "borrower_id": "B-01",
        "action_type": "PROPOSAL_REVIEW",
        "risk_tier": 4,
        "proposed_diff": {},
        "ai_reasoning": "some reason",
        "human_decision": "APPROVED",
    }
    
    result = await append_audit_log(mock_session, data)
    assert isinstance(result, StrictAuditLedger)
    assert result.workflow_thread_id == "thread-1"
    assert result.action_type == "PROPOSAL_REVIEW"
    mock_session.add.assert_called_once()
    mock_session.commit.assert_called_once()

@pytest.mark.asyncio
async def test_get_document_evidence():
    from sqlalchemy.dialects import postgresql

    mock_session = AsyncMock()
    mock_doc = DocumentEvidence(id=uuid.uuid4(), borrower_id="B-01", status="COMPLETED")
    mock_result = MagicMock()
    mock_result.scalar_one_or_none.return_value = mock_doc
    mock_session.execute = AsyncMock(return_value=mock_result)

    result = await get_document_evidence(mock_session, "B-01")
    assert result.borrower_id == "B-01"
    mock_session.execute.assert_called_once()
    stmt = mock_session.execute.call_args[0][0]
    compiled = str(stmt.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
    assert "document_evidence.status = 'COMPLETED'" in compiled

@pytest.mark.asyncio
async def test_get_audit_ledger():
    mock_session = AsyncMock()
    mock_result = MagicMock()
    mock_scalars = MagicMock()
    mock_scalars.all.return_value = ["mock_record"]
    mock_result.scalars.return_value = mock_scalars
    mock_session.execute = AsyncMock(return_value=mock_result)
    
    result = await get_audit_ledger(mock_session, "B-01")
    assert result == ["mock_record"]
    mock_session.execute.assert_called_once()


@pytest.mark.asyncio
async def test_init_db_runs_only_select_1():
    from app.core.database import init_db

    mock_conn = AsyncMock()
    mock_cm = MagicMock()
    mock_cm.__aenter__ = AsyncMock(return_value=mock_conn)
    mock_cm.__aexit__ = AsyncMock(return_value=False)

    mock_engine = MagicMock()
    mock_engine.connect.return_value = mock_cm

    with patch("app.core.database.engine", mock_engine):
        await init_db()

    mock_conn.execute.assert_called_once()
    executed_sql = str(mock_conn.execute.call_args[0][0])
    assert executed_sql.strip().upper() == "SELECT 1"
    mock_conn.run_sync.assert_not_called()


def test_alembic_baseline_head_exists():
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    cfg = Config("alembic.ini")
    script = ScriptDirectory.from_config(cfg)
    revisions = [rev.revision for rev in script.walk_revisions()]
    assert len(script.get_heads()) == 1
    assert "20261201_1820" in revisions
