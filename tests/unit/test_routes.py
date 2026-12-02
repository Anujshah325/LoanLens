import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

# Import the router and dependencies
from app.api.deps import get_current_reviewer
from app.api.routes import get_checkpointer, router
from app.core.database import get_db
from app.repositories.reviewers_repo import Reviewer

# Create a test app
app = FastAPI()
app.include_router(router)


# Override dependencies
async def override_get_db():
    yield AsyncMock()


async def override_get_checkpointer():
    yield AsyncMock()


def _make_reviewer(role: str) -> Reviewer:
    return Reviewer(
        id=uuid.UUID("11111111-1111-1111-1111-111111111111"),
        display_name="test-reviewer",
        email=None,
        role=role,
        api_key_prefix="ll_testprefi",
        api_key_hash="0" * 64,
        is_active=True,
        created_at=datetime.now(UTC),
    )


async def override_get_current_reviewer():
    return _make_reviewer("ADMIN")


app.dependency_overrides[get_db] = override_get_db
app.dependency_overrides[get_checkpointer] = override_get_checkpointer
app.dependency_overrides[get_current_reviewer] = override_get_current_reviewer


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.asyncio
@patch("app.api.routes.document_service.generate_upload_url", new_callable=AsyncMock)
async def test_get_presigned_url(mock_generate):
    mock_generate.return_value = {"url": "http://s3"}
    
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        response = await ac.post(
            "/documents/presigned-url",
            json={"borrower_id": "B-01", "document_type": "BANK", "filename": "test.pdf"}
        )
        
    assert response.status_code == 200
    assert response.json() == {"url": "http://s3"}
    mock_generate.assert_called_once()


@pytest.mark.asyncio
@patch("app.api.routes.document_service.process_document", new_callable=AsyncMock)
async def test_process_document(mock_process):
    mock_process.return_value = {"status": "PROCESSING"}
    
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        response = await ac.post(
            "/documents/doc-123/process",
            json={"borrower_id": "B-01", "s3_key": "key", "document_type": "BANK"}
        )
        
    assert response.status_code == 200
    assert response.json() == {"status": "PROCESSING"}
    mock_process.assert_called_once()


@pytest.mark.asyncio
@patch("app.api.routes.workflow_orchestration_service.enqueue_start", new_callable=AsyncMock)
async def test_start_workflow(mock_start):
    mock_start.return_value = {"status": "accepted", "thread_id": "thread-1"}

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        response = await ac.post(
            "/workflows/start",
            json={"borrower_id": "B-01"}
        )

    assert response.status_code == 202
    assert response.json() == {"status": "accepted", "thread_id": "thread-1"}
    mock_start.assert_called_once()


@pytest.mark.asyncio
@patch("app.api.routes.workflow_orchestration_service.resume", new_callable=AsyncMock)
async def test_resume_workflow(mock_resume):
    mock_resume.return_value = {"status": "done"}
    app.dependency_overrides[get_current_reviewer] = lambda: _make_reviewer("UNDERWRITER")
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as ac:
            response = await ac.post(
                "/workflows/thread-1/resume",
                json={"decision": "APPROVED", "comments": "ok"}
            )
    finally:
        app.dependency_overrides[get_current_reviewer] = override_get_current_reviewer

    assert response.status_code == 200
    assert response.json() == {"status": "done"}
    mock_resume.assert_called_once()


@pytest.mark.asyncio
@patch("app.api.routes.audit_service.verify_chain", new_callable=AsyncMock)
async def test_verify_audit_chain(mock_verify):
    mock_verify.return_value = {"chain_intact": True}
    
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        response = await ac.get("/audit/verify/B-01")
        
    assert response.status_code == 200
    assert response.json() == {"chain_intact": True}
    mock_verify.assert_called_once()
