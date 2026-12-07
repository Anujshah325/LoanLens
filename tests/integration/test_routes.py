"""
tests/integration/test_routes.py
---------------------------------
Integration tests for the FastAPI routes using httpx AsyncClient.
Updated to match the Stage 1 & Stage 3 refactored endpoints.
"""

import asyncio
import sys
import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

sys.modules.setdefault("mlflow", MagicMock())
sys.modules.setdefault("langchain_openai", MagicMock())
sys.modules.setdefault("langchain_anthropic", MagicMock())
sys.modules.setdefault("langchain_nvidia_ai_endpoints", MagicMock())

from httpx import ASGITransport, AsyncClient  # noqa: E402

from app.api.deps import get_current_reviewer  # noqa: E402
from app.core.database import get_db  # noqa: E402
from app.main import app  # noqa: E402
from app.repositories.reviewers_repo import Reviewer  # noqa: E402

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
