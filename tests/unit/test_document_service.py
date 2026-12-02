from unittest.mock import patch, MagicMock, AsyncMock, mock_open
import pytest
import uuid
from datetime import datetime
from app.services.document_service import document_service

@pytest.mark.asyncio
@patch("app.services.document_service.generate_presigned_post")
@patch("app.services.document_service.save_document_evidence")
async def test_generate_upload_url(mock_save, mock_presigned):
    mock_db = AsyncMock()
    
    mock_doc = MagicMock()
    mock_doc.id = uuid.uuid4()
    mock_save.return_value = mock_doc
    
    mock_presigned.return_value = {"url": "https://s3.amazonaws.com", "fields": {}}
    
    result = await document_service.generate_upload_url(
        filename="test.pdf",
        borrower_id="B-01",
        document_type="BANK_STATEMENT",
        db=mock_db
    )
    
    assert result["borrower_id"] == "B-01"
    assert "document_id" in result
    assert "s3_key" in result
    assert "presigned_post" in result
    mock_save.assert_called_once()
    mock_presigned.assert_called_once()


@pytest.mark.asyncio
@patch("app.services.document_service.save_document_evidence")
async def test_upload_local(mock_save):
    # Mock celery task - patch inside the app.worker space since the method imports it
    with patch("app.worker.process_document_task.delay") as mock_delay:
        mock_db = AsyncMock()
        mock_file = AsyncMock()
        mock_file.read.side_effect = [b"chunk1", b"chunk2", b""] # simulate reads
        
        mock_doc = MagicMock()
        mock_doc.id = uuid.uuid4()
        mock_save.return_value = mock_doc
        
        with patch("builtins.open", mock_open()) as mocked_file:
            result = await document_service.upload_local(
                file=mock_file,
                borrower_id="B-01",
                document_type="BANK_STATEMENT",
                db=mock_db
            )
            
        assert result["status"] == "PROCESSING"
        assert result["borrower_id"] == "B-01"
        mock_save.assert_called_once()
        mock_delay.assert_called_once()


@pytest.mark.asyncio
async def test_process_document():
    with patch("app.worker.process_document_task.delay") as mock_delay:
        result = await document_service.process_document(
            document_id="doc-123",
            s3_key="key",
            borrower_id="B-01",
            document_type="BANK_STATEMENT"
        )
        assert result["status"] == "PROCESSING"
        assert result["document_id"] == "doc-123"
        mock_delay.assert_called_once_with("doc-123", "B-01", "BANK_STATEMENT", "key")


@pytest.mark.asyncio
async def test_get_document_status_success():
    mock_db = AsyncMock()
    mock_result = MagicMock()
    mock_doc = MagicMock()
    
    mock_doc.id = uuid.uuid4()
    mock_doc.status = "COMPLETED"
    mock_doc.borrower_id = "B-01"
    mock_doc.extracted_at = datetime.utcnow()
    
    mock_result.scalar_one_or_none.return_value = mock_doc
    mock_db.execute.return_value = mock_result
    
    # Needs valid UUID string
    doc_id_str = str(mock_doc.id)
    result = await document_service.get_document_status(doc_id_str, db=mock_db)
    
    assert result["status"] == "COMPLETED"
    assert result["borrower_id"] == "B-01"
    assert "extracted_at" in result
    mock_db.execute.assert_called_once()


@pytest.mark.asyncio
async def test_get_document_status_not_found():
    mock_db = AsyncMock()
    mock_result = MagicMock()
    mock_result.scalar_one_or_none.return_value = None
    mock_db.execute.return_value = mock_result
    
    doc_id_str = str(uuid.uuid4())
    with pytest.raises(LookupError, match="not found"):
        await document_service.get_document_status(doc_id_str, db=mock_db)
