"""Tests for background workflow execution, shared checkpointer, and COMPLETED evidence (P0-06)."""

import sys
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import Request
from httpx import ASGITransport, AsyncClient
from langgraph.checkpoint.memory import MemorySaver

sys.modules.setdefault("mlflow", MagicMock())
sys.modules.setdefault("langchain_openai", MagicMock())
sys.modules.setdefault("langchain_anthropic", MagicMock())
sys.modules.setdefault("langchain_nvidia_ai_endpoints", MagicMock())

from app.api.deps import get_current_reviewer  # noqa: E402
from app.api.routes import get_checkpointer  # noqa: E402
from app.core.database import DocumentEvidence, get_db  # noqa: E402
from app.main import app  # noqa: E402
from app.repositories.reviewers_repo import Reviewer  # noqa: E402
from app.services.workflow_service import workflow_orchestration_service  # noqa: E402
from app.worker import celery_app  # noqa: E402


def _admin_reviewer() -> Reviewer:
    return Reviewer(
        id=uuid.uuid4(),
        display_name="admin",
        email=None,
        role="ADMIN",
        api_key_prefix="ll_testprefi",
        api_key_hash="0" * 64,
        is_active=True,
        created_at=datetime.now(UTC),
    )


@pytest.mark.asyncio
async def test_workflows_start_eager_celery_returns_202_and_pauses_at_human_gate():
    shared_checkpointer = MemorySaver()
    doc = DocumentEvidence(
        id=uuid.uuid4(),
        borrower_id="B-EAGER",
        document_type="BANK_STATEMENT",
        status="COMPLETED",
        structured_data={
            "document_id": "doc-eager",
            "source_file": "bank.pdf",
            "extracted_entities": {"full_markdown": "Sample statement", "is_large_doc": False},
        },
    )

    @asynccontextmanager
    async def _session_cm():
        s = AsyncMock()
        yield s

    async def _override_db():
        yield AsyncMock()

    app.state.checkpointer = shared_checkpointer
    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_reviewer] = _admin_reviewer

    prev_eager = celery_app.conf.task_always_eager
    celery_app.conf.task_always_eager = True
    try:
        with (
            patch(
                "app.services.workflow_service.get_document_evidence",
                new_callable=AsyncMock,
                return_value=doc,
            ),
            patch("app.services.workflow_service.AsyncSessionLocal", return_value=_session_cm()),
            patch(
                "app.worker._get_worker_checkpointer",
                new_callable=AsyncMock,
                return_value=shared_checkpointer,
            ),
            patch("app.services.workflow._get_llm", return_value=None),
        ):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
                start_resp = await ac.post(
                    "/api/v1/workflows/start",
                    json={"borrower_id": "B-EAGER"},
                )
                assert start_resp.status_code == 202
                body = start_resp.json()
                assert body["status"] == "accepted"
                thread_id = body["thread_id"]

                pending_resp = await ac.get(
                    f"/api/v1/workflows/{thread_id}/pending-proposal",
                )
                assert pending_resp.status_code == 200
                assert pending_resp.json()["status"] == "pending_review"
                assert pending_resp.json()["risk_tier"] == 2
    finally:
        celery_app.conf.task_always_eager = prev_eager
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_current_reviewer, None)
        app.state.checkpointer = None


@pytest.mark.asyncio
async def test_get_checkpointer_reuses_app_state_instance():
    shared = MemorySaver()
    scope = {"type": "http", "app": app}
    req = Request(scope)
    app.state.checkpointer = shared
    try:
        cp1 = await get_checkpointer(req)
        cp2 = await get_checkpointer(req)
        assert cp1 is shared
        assert cp2 is shared
    finally:
        app.state.checkpointer = None


@pytest.mark.asyncio
async def test_enqueue_start_rejects_when_no_completed_evidence():
    mock_db = AsyncMock()
    with patch(
        "app.services.workflow_service.get_document_evidence",
        new_callable=AsyncMock,
        return_value=None,
    ):
        with pytest.raises(LookupError, match="No completed document evidence"):
            await workflow_orchestration_service.enqueue_start(
                borrower_id="B-PROCESSING",
                callback_url=None,
                db=mock_db,
            )


@pytest.mark.asyncio
async def test_get_pending_proposal_returns_pending_before_first_checkpoint():
    mock_graph = MagicMock()
    snapshot = MagicMock()
    snapshot.next = ()
    snapshot.values = {}
    mock_graph.aget_state = AsyncMock(return_value=snapshot)

    with patch("app.services.workflow_service.get_compiled_graph", return_value=mock_graph):
        res = await workflow_orchestration_service.get_pending_proposal(
            thread_id="queued-thread",
            checkpointer=MemorySaver(),
        )

    assert res == {"status": "pending", "thread_id": "queued-thread"}
