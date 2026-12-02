"""
tests/integration/test_routes.py
---------------------------------
Integration tests for the FastAPI routes using httpx AsyncClient.
Updated to match the Stage 1 & Stage 3 refactored endpoints.
"""
import sys
import asyncio
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

import io
import uuid
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio

sys.modules.setdefault("mlflow", MagicMock())
sys.modules.setdefault("langchain_openai", MagicMock())
sys.modules.setdefault("langchain_anthropic", MagicMock())
sys.modules.setdefault("langchain_nvidia_ai_endpoints", MagicMock())

from datetime import UTC, datetime
from httpx import AsyncClient, ASGITransport
from app.api.deps import get_current_reviewer
from app.core.database import get_db
from app.main import app
from app.repositories.reviewers_repo import Reviewer

API_KEY = "ll_test-key-not-secret-12345678901234567890"
AUTH_HEADERS = {"X-API-Key": API_KEY}


def _mock_reviewer(role: str = "ADMIN") -> Reviewer:
    return Reviewer(
        id=uuid.UUID("11111111-1111-1111-1111-111111111111"),
        display_name=f"test-{role.lower()}",
        email=None,
        role=role,
        api_key_prefix=API_KEY[:12],
        api_key_hash="0" * 64,
        is_active=True,
        created_at=datetime.now(UTC),
    )


@pytest_asyncio.fixture
async def client():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac


@pytest_asyncio.fixture
async def authed_as():
    def _set_role(role: str):
        async def _override_db():
            yield AsyncMock()

        async def _override_reviewer():
            return _mock_reviewer(role)

        app.dependency_overrides[get_db] = _override_db
        app.dependency_overrides[get_current_reviewer] = _override_reviewer

    yield _set_role
    app.dependency_overrides.pop(get_db, None)
    app.dependency_overrides.pop(get_current_reviewer, None)


class TestHealthCheck:
    def test_app_title_is_loanlens(self):
        assert app.title == "LoanLens API"

    @pytest.mark.asyncio
    async def test_health_returns_200_liveness(self, client: AsyncClient):
        resp = await client.get("/health")
        assert resp.status_code == 200
        assert resp.json()["status"] == "ok"

    @pytest.mark.asyncio
    async def test_ready_returns_200_when_db_and_storage_ok(self, client: AsyncClient):
        with (
            patch("app.main.AsyncSessionLocal") as mock_session_cls,
            patch("app.main.check_storage_ready") as mock_storage,
        ):
            mock_session = AsyncMock()
            mock_session.__aenter__ = AsyncMock(return_value=mock_session)
            mock_session.__aexit__ = AsyncMock(return_value=False)
            mock_session.execute = AsyncMock()
            mock_session_cls.return_value = mock_session

            resp = await client.get("/ready")

        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "ready"
        assert body["database"] == "connected"
        assert body["storage"] == "connected"
        assert "checkpointer" in body
        mock_storage.assert_called_once()

    @pytest.mark.asyncio
    async def test_ready_returns_503_when_db_fails(self, client: AsyncClient):
        with (
            patch("app.main.AsyncSessionLocal") as mock_session_cls,
            patch("app.main.check_storage_ready"),
        ):
            mock_session = AsyncMock()
            mock_session.__aenter__ = AsyncMock(return_value=mock_session)
            mock_session.__aexit__ = AsyncMock(return_value=False)
            mock_session.execute = AsyncMock(side_effect=RuntimeError("db down"))
            mock_session_cls.return_value = mock_session

            resp = await client.get("/ready")

        assert resp.status_code == 503
        assert resp.json()["database"] == "unreachable"

    @pytest.mark.asyncio
    async def test_ready_returns_503_when_storage_fails(self, client: AsyncClient):
        with (
            patch("app.main.AsyncSessionLocal") as mock_session_cls,
            patch("app.main.check_storage_ready", side_effect=RuntimeError("s3 down")),
        ):
            mock_session = AsyncMock()
            mock_session.__aenter__ = AsyncMock(return_value=mock_session)
            mock_session.__aexit__ = AsyncMock(return_value=False)
            mock_session.execute = AsyncMock()
            mock_session_cls.return_value = mock_session

            resp = await client.get("/ready")

        assert resp.status_code == 503
        assert resp.json()["storage"] == "unreachable"


class TestDocumentIngestion:
    @pytest.mark.asyncio
    async def test_presigned_url_requires_api_key(self, client: AsyncClient):
        resp = await client.post("/api/v1/documents/presigned-url", json={"borrower_id": "B-001"})
        assert resp.status_code == 401

    @pytest.mark.asyncio
    async def test_presigned_url_success(self, client: AsyncClient, authed_as):
        authed_as("INTAKE")
        with patch("app.api.routes.document_service.generate_upload_url", new_callable=AsyncMock) as mock_gen:
            mock_gen.return_value = {"presigned_post": {}, "s3_key": "test.pdf"}
            resp = await client.post(
                "/api/v1/documents/presigned-url",
                headers=AUTH_HEADERS,
                json={"borrower_id": "B-001", "filename": "test.pdf"}
            )
        assert resp.status_code == 200
        assert "presigned_post" in resp.json()

    @pytest.mark.asyncio
    async def test_process_document_success(self, client: AsyncClient, authed_as):
        authed_as("INTAKE")
        doc_id = str(uuid.uuid4())
        with patch("app.api.routes.document_service.process_document", new_callable=AsyncMock) as mock_proc:
            mock_proc.return_value = {"status": "PROCESSING", "document_id": doc_id}
            resp = await client.post(
                f"/api/v1/documents/{doc_id}/process",
                headers=AUTH_HEADERS,
                json={"s3_key": "test.pdf", "borrower_id": "B-001"}
            )
        assert resp.status_code == 200
        assert resp.json()["status"] == "PROCESSING"


class TestWorkflowStart:
    BASE_URL = "/api/v1/workflows/start"

    @pytest.mark.asyncio
    async def test_start_requires_api_key(self, client: AsyncClient):
        resp = await client.post(self.BASE_URL, json={"borrower_id": "B-001"})
        assert resp.status_code == 401

    @pytest.mark.asyncio
    async def test_start_returns_404_when_no_evidence(self, client: AsyncClient, authed_as):
        authed_as("ADMIN")
        with patch("app.api.routes.workflow_orchestration_service.enqueue_start", new_callable=AsyncMock) as mock_start:
            mock_start.side_effect = LookupError("No completed document evidence found")
            resp = await client.post(
                self.BASE_URL,
                headers=AUTH_HEADERS,
                json={"borrower_id": "NONEXISTENT"},
            )
        assert resp.status_code == 404


class TestWorkflowResume:
    def url(self, thread_id="abc-123"):
        return f"/api/v1/workflows/{thread_id}/resume"

    @pytest.mark.asyncio
    async def test_resume_requires_api_key(self, client: AsyncClient):
        resp = await client.post(self.url(), json={"decision": "APPROVED"})
        assert resp.status_code == 401

    @pytest.mark.asyncio
    async def test_resume_rejects_invalid_decision(self, client: AsyncClient, authed_as):
        authed_as("UNDERWRITER")
        resp = await client.post(
            self.url(),
            headers=AUTH_HEADERS,
            json={"decision": "YES_PLEASE"},
        )
        assert resp.status_code == 422

    @pytest.mark.asyncio
    async def test_resume_accepts_rejected(self, client: AsyncClient, authed_as):
        authed_as("UNDERWRITER")
        with patch("app.api.routes.workflow_orchestration_service.resume", new_callable=AsyncMock) as mock_resume:
            mock_resume.return_value = {"status": "resumed"}
            resp = await client.post(
                self.url(),
                headers=AUTH_HEADERS,
                json={"decision": "REJECTED", "comments": "Figures don't add up."},
            )
        assert resp.status_code == 200
        assert mock_resume.call_args.kwargs["reviewer_id"] == "11111111-1111-1111-1111-111111111111"


class TestAuditLedger:
    @pytest.mark.asyncio
    async def test_ledger_requires_api_key(self, client: AsyncClient):
        resp = await client.get("/api/v1/audit/ledger/B-001")
        assert resp.status_code == 401

    @pytest.mark.asyncio
    async def test_ledger_returns_empty_list_for_unknown_borrower(self, client: AsyncClient, authed_as):
        authed_as("UNDERWRITER")
        with patch("app.api.routes.audit_service.get_ledger", new_callable=AsyncMock) as mock_ledger:
            mock_ledger.return_value = []
            resp = await client.get(
                "/api/v1/audit/ledger/UNKNOWN-BORROWER",
                headers=AUTH_HEADERS,
            )
        assert resp.status_code == 200
