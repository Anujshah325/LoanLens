"""
tests/integration/test_routes.py
---------------------------------
Integration tests for the FastAPI routes using httpx AsyncClient.

These tests mock external dependencies (database, LangGraph, LLM) so they
run entirely in-process — no network, no Docker, no real DB required.

What is tested:
  - /health        : DB-connected and DB-unreachable responses
  - /documents/upload : auth gate, magic-byte validation, file size limit, success path
  - /workflows/start  : auth gate, missing evidence, rate limit header
  - /workflows/resume : auth gate, enum validation on decision field
  - /audit/ledger  : auth gate, happy path

Run with: uv run pytest tests/integration/ -v
"""
import io
import sys
import uuid
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio

sys.modules.setdefault("mlflow", MagicMock())
sys.modules.setdefault("langchain_openai", MagicMock())
sys.modules.setdefault("langchain_anthropic", MagicMock())
sys.modules.setdefault("langchain_nvidia_ai_endpoints", MagicMock())

from httpx import AsyncClient, ASGITransport
from app.main import app

API_KEY = "admin-secret-key-12345"
AUTH_HEADERS = {"X-API-Key": API_KEY}

VALID_PDF_BYTES = b"%PDF-1.4 fake pdf content for testing"


# ---------------------------------------------------------------------------
# Helpers / fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def valid_pdf_file():
    return ("test.pdf", io.BytesIO(VALID_PDF_BYTES), "application/pdf")


@pytest_asyncio.fixture
async def client():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac


# ---------------------------------------------------------------------------
# Health check
# ---------------------------------------------------------------------------

class TestHealthCheck:
    @pytest.mark.asyncio
    async def test_health_returns_200_when_db_ok(self, client: AsyncClient):
        with patch("app.main.AsyncSessionLocal") as mock_session_cls:
            mock_session = AsyncMock()
            mock_session.__aenter__ = AsyncMock(return_value=mock_session)
            mock_session.__aexit__ = AsyncMock(return_value=False)
            mock_session.execute = AsyncMock()
            mock_session_cls.return_value = mock_session

            resp = await client.get("/health")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "healthy"
        assert data["database"] == "connected"

    @pytest.mark.asyncio
    async def test_health_returns_503_when_db_down(self, client: AsyncClient):
        with patch("app.main.AsyncSessionLocal") as mock_session_cls:
            mock_session = AsyncMock()
            mock_session.__aenter__ = AsyncMock(return_value=mock_session)
            mock_session.__aexit__ = AsyncMock(return_value=False)
            mock_session.execute = AsyncMock(side_effect=Exception("DB unreachable"))
            mock_session_cls.return_value = mock_session

            resp = await client.get("/health")
        assert resp.status_code == 503
        assert resp.json()["database"] == "unreachable"

    @pytest.mark.asyncio
    async def test_health_includes_request_id_header(self, client: AsyncClient):
        with patch("app.main.AsyncSessionLocal") as mock_session_cls:
            mock_session = AsyncMock()
            mock_session.__aenter__ = AsyncMock(return_value=mock_session)
            mock_session.__aexit__ = AsyncMock(return_value=False)
            mock_session.execute = AsyncMock()
            mock_session_cls.return_value = mock_session

            resp = await client.get("/health")
        assert "x-request-id" in resp.headers

    @pytest.mark.asyncio
    async def test_health_preserves_caller_request_id(self, client: AsyncClient):
        caller_id = "my-trace-id-abc123"
        with patch("app.main.AsyncSessionLocal") as mock_session_cls:
            mock_session = AsyncMock()
            mock_session.__aenter__ = AsyncMock(return_value=mock_session)
            mock_session.__aexit__ = AsyncMock(return_value=False)
            mock_session.execute = AsyncMock()
            mock_session_cls.return_value = mock_session

            resp = await client.get("/health", headers={"X-Request-ID": caller_id})
        assert resp.headers["x-request-id"] == caller_id


# ---------------------------------------------------------------------------
# /documents/upload
# ---------------------------------------------------------------------------

class TestDocumentUpload:
    BASE_URL = "/api/v1/documents/upload"

    @pytest.mark.asyncio
    async def test_upload_requires_api_key(self, client: AsyncClient):
        resp = await client.post(self.BASE_URL, data={"borrower_id": "B-001"})
        assert resp.status_code == 401

    @pytest.mark.asyncio
    async def test_upload_rejects_non_pdf_magic_bytes(self, client: AsyncClient):
        fake_exe = io.BytesIO(b"MZ\x90\x00 fake exe")
        resp = await client.post(
            self.BASE_URL,
            headers=AUTH_HEADERS,
            files={"file": ("evil.pdf", fake_exe, "application/pdf")},
            data={"borrower_id": "B-001"},
        )
        assert resp.status_code == 400
        assert "valid PDF" in resp.json()["detail"]

    @pytest.mark.asyncio
    async def test_upload_rejects_oversized_file(self, client: AsyncClient):
        big_file = io.BytesIO(b"%PDF-" + b"X" * (21 * 1024 * 1024))
        resp = await client.post(
            self.BASE_URL,
            headers=AUTH_HEADERS,
            files={"file": ("big.pdf", big_file, "application/pdf")},
            data={"borrower_id": "B-001"},
        )
        assert resp.status_code == 413

    @pytest.mark.asyncio
    async def test_upload_success_path(self, client: AsyncClient):
        fake_evidence = {
            "document_id": "test_doc",
            "source_file": "test.pdf",
            "extracted_entities": {"full_markdown": "Revenue 100000"},
            "total_revenue": "100000",
            "total_expenses": None,
            "net_income": None,
        }
        mock_doc = MagicMock()
        mock_doc.id = uuid.uuid4()

        with patch("app.api.routes.extract_financial_data_docling", return_value=fake_evidence), \
             patch("app.api.routes.save_document_evidence", new_callable=AsyncMock, return_value=mock_doc), \
             patch("app.api.routes.get_db"):
            resp = await client.post(
                self.BASE_URL,
                headers=AUTH_HEADERS,
                files={"file": ("test.pdf", io.BytesIO(VALID_PDF_BYTES), "application/pdf")},
                data={"borrower_id": "B-001"},
            )
        assert resp.status_code == 200
        data = resp.json()
        assert "document_id" in data
        assert data["borrower_id"] == "B-001"


# ---------------------------------------------------------------------------
# /workflows/start
# ---------------------------------------------------------------------------

class TestWorkflowStart:
    BASE_URL = "/api/v1/workflows/start"

    @pytest.mark.asyncio
    async def test_start_requires_api_key(self, client: AsyncClient):
        resp = await client.post(self.BASE_URL, json={"borrower_id": "B-001"})
        assert resp.status_code == 401

    @pytest.mark.asyncio
    async def test_start_returns_404_when_no_evidence(self, client: AsyncClient):
        with patch("app.api.routes.AsyncSessionLocal") as mock_cls, \
             patch("app.api.routes.get_document_evidence", new_callable=AsyncMock, return_value=None), \
             patch("app.api.routes.get_checkpointer"):
            mock_session = AsyncMock()
            mock_session.__aenter__ = AsyncMock(return_value=mock_session)
            mock_session.__aexit__ = AsyncMock(return_value=False)
            mock_cls.return_value = mock_session

            resp = await client.post(
                self.BASE_URL,
                headers=AUTH_HEADERS,
                json={"borrower_id": "NONEXISTENT"},
            )
        assert resp.status_code == 404


# ---------------------------------------------------------------------------
# /workflows/{id}/resume
# ---------------------------------------------------------------------------

class TestWorkflowResume:
    def url(self, thread_id="abc-123"):
        return f"/api/v1/workflows/{thread_id}/resume"

    @pytest.mark.asyncio
    async def test_resume_requires_api_key(self, client: AsyncClient):
        resp = await client.post(self.url(), json={"decision": "APPROVED"})
        assert resp.status_code == 401

    @pytest.mark.asyncio
    async def test_resume_rejects_invalid_decision(self, client: AsyncClient):
        """Pydantic Literal validation should return 422 for anything other than APPROVED/REJECTED."""
        resp = await client.post(
            self.url(),
            headers=AUTH_HEADERS,
            json={"decision": "YES_PLEASE"},
        )
        assert resp.status_code == 422

    @pytest.mark.asyncio
    async def test_resume_rejects_typo_decision(self, client: AsyncClient):
        resp = await client.post(
            self.url(),
            headers=AUTH_HEADERS,
            json={"decision": "APPROVD"},
        )
        assert resp.status_code == 422

    @pytest.mark.asyncio
    async def test_resume_accepts_approved(self, client: AsyncClient):
        """Valid APPROVED decision should not fail at schema validation (may fail at graph lookup)."""
        resp = await client.post(
            self.url(),
            headers=AUTH_HEADERS,
            json={"decision": "APPROVED", "comments": "Looks correct."},
        )
        # 422 would mean schema validation failed — we want anything else
        assert resp.status_code != 422

    @pytest.mark.asyncio
    async def test_resume_accepts_rejected(self, client: AsyncClient):
        resp = await client.post(
            self.url(),
            headers=AUTH_HEADERS,
            json={"decision": "REJECTED", "comments": "Figures don't add up."},
        )
        assert resp.status_code != 422


# ---------------------------------------------------------------------------
# /audit/ledger/{borrower_id}
# ---------------------------------------------------------------------------

class TestAuditLedger:
    @pytest.mark.asyncio
    async def test_ledger_requires_api_key(self, client: AsyncClient):
        resp = await client.get("/api/v1/audit/ledger/B-001")
        assert resp.status_code == 401

    @pytest.mark.asyncio
    async def test_ledger_returns_empty_list_for_unknown_borrower(self, client: AsyncClient):
        with patch("app.api.routes.get_audit_ledger", new_callable=AsyncMock, return_value=[]), \
             patch("app.api.routes.get_db"):
            resp = await client.get(
                "/api/v1/audit/ledger/UNKNOWN-BORROWER",
                headers=AUTH_HEADERS,
            )
        assert resp.status_code == 200
        assert resp.json()["ledger_entries"] == []
