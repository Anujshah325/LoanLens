"""HTTP integration tests for GET /auth/me (FQ-1) and M13 Review + Decision endpoints (P1-12)."""

import asyncio
import sys
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

sys.modules.setdefault("mlflow", MagicMock())
sys.modules.setdefault("langchain_openai", MagicMock())
sys.modules.setdefault("langchain_anthropic", MagicMock())
sys.modules.setdefault("langchain_nvidia_ai_endpoints", MagicMock())

import pytest  # noqa: E402
import pytest_asyncio  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402

from app.api.deps import get_current_reviewer  # noqa: E402
from app.core.database import get_db  # noqa: E402
from app.core.errors import InvalidApiKeyError  # noqa: E402
from app.domain.enums import AnalysisRunStatus, ApplicationStatus, ReviewerRole  # noqa: E402
from app.main import app  # noqa: E402
from app.repositories.analysis_repo import AnalysisMetric, AnalysisRun, Finding  # noqa: E402
from app.repositories.applications_repo import LoanApplication  # noqa: E402
from app.repositories.decisions_repo import CreditMemo  # noqa: E402
from app.repositories.documents_repo import SubmissionPage  # noqa: E402
from app.repositories.policies_repo import PolicyProfile  # noqa: E402
from app.repositories.reviewers_repo import Reviewer  # noqa: E402
from app.repositories.submissions_repo import Submission, SubmissionFile  # noqa: E402
from app.services.policy_service import load_profile_file  # noqa: E402

PROFILES_DIR = Path(__file__).resolve().parents[2] / "policies" / "profiles"
WC_SPEC = load_profile_file(PROFILES_DIR / "working_capital_small.yaml").spec


def _make_reviewer(role: ReviewerRole, rev_id: uuid.UUID | None = None) -> Reviewer:
    now = datetime.now(UTC)
    return Reviewer(
        id=rev_id or uuid.uuid4(),
        display_name=f"Reviewer {role.title()}",
        email=f"{role.lower()}@loanlens.test",
        role=str(role),
        api_key_prefix="ll_test_pref",
        api_key_hash="0" * 64,
        is_active=True,
        created_at=now,
        last_used_at=now,
        deactivated_at=None,
    )


@pytest_asyncio.fixture
async def api_client():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client
    app.dependency_overrides.clear()


def _override_auth(reviewer: Reviewer):
    async def _db():
        yield AsyncMock()

    async def _rev():
        return reviewer

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[get_current_reviewer] = _rev


class TestAuthMeEndpoint:
    @pytest.mark.asyncio
    async def test_auth_me_requires_api_key_and_rejects_invalid_key(self, api_client: AsyncClient):
        async def _db():
            yield AsyncMock()

        app.dependency_overrides[get_db] = _db
        app.dependency_overrides.pop(get_current_reviewer, None)

        resp_missing = await api_client.get("/api/v1/auth/me")
        assert resp_missing.status_code == 401
        assert resp_missing.json()["error"]["code"] == "ERR_UNAUTHENTICATED"

        with patch(
            "app.api.deps.authenticate",
            AsyncMock(side_effect=InvalidApiKeyError("Invalid or inactive API key.")),
        ):
            resp_bad = await api_client.get(
                "/api/v1/auth/me", headers={"X-API-Key": "ll_invalid_key"}
            )
        assert resp_bad.status_code == 403
        assert resp_bad.json()["error"]["code"] == "ERR_INVALID_API_KEY"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "role",
        [ReviewerRole.ADMIN, ReviewerRole.UNDERWRITER, ReviewerRole.INTAKE],
    )
    async def test_auth_me_returns_caller_profile_for_all_roles_without_secret(
        self, api_client: AsyncClient, role: ReviewerRole
    ):
        rev = _make_reviewer(role)
        _override_auth(rev)

        resp = await api_client.get("/api/v1/auth/me")
        assert resp.status_code == 200
        body = resp.json()
        assert body["id"] == str(rev.id)
        assert body["role"] == str(role)
        assert body["display_name"] == rev.display_name
        assert body["email"] == rev.email
        assert body["is_active"] is True
        assert "api_key_hash" not in body
        assert "api_key_prefix" not in body

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("env_name", "flag"),
        [("prod", True), ("staging", True), ("test", True), ("dev", False)],
    )
    async def test_dev_login_disabled_unless_dev_and_opted_in(
        self, api_client: AsyncClient, env_name: str, flag: bool, monkeypatch: pytest.MonkeyPatch
    ):
        async def _db():
            yield AsyncMock()

        app.dependency_overrides[get_db] = _db
        monkeypatch.setattr("app.api.routers.auth.settings.APP_ENV", env_name)
        monkeypatch.setattr("app.api.routers.auth.settings.ENABLE_DEV_LOGIN", flag)

        mode_resp = await api_client.get("/api/v1/auth/dev-mode")
        assert mode_resp.status_code == 200
        assert mode_resp.json() == {"dev_quick_login": False}

        login_resp = await api_client.post("/api/v1/auth/dev-login", json={"role": "INTAKE"})
        assert login_resp.status_code == 404
        assert login_resp.json()["error"]["code"] == "ERR_NOT_FOUND"

    @pytest.mark.asyncio
    async def test_dev_login_issues_ephemeral_key_in_dev_mode(
        self, api_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
    ):
        async def _db():
            yield AsyncMock()

        app.dependency_overrides[get_db] = _db
        monkeypatch.setattr("app.api.routers.auth.settings.APP_ENV", "dev")
        monkeypatch.setattr("app.api.routers.auth.settings.ENABLE_DEV_LOGIN", True)

        dev_rev = _make_reviewer(ReviewerRole.UNDERWRITER)
        with patch(
            "app.api.routers.auth.issue_dev_operator_session",
            new_callable=AsyncMock,
            return_value=(dev_rev, "ll_dev_ephemeral_key_1234567890"),
        ):
            mode_resp = await api_client.get("/api/v1/auth/dev-mode")
            assert mode_resp.status_code == 200
            assert mode_resp.json() == {"dev_quick_login": True}

            login_resp = await api_client.post(
                "/api/v1/auth/dev-login", json={"role": "UNDERWRITER"}
            )
        assert login_resp.status_code == 200
        payload = login_resp.json()
        assert payload["api_key"] == "ll_dev_ephemeral_key_1234567890"
        assert payload["reviewer"]["role"] == "UNDERWRITER"


class TestReviewEndpointsRBACAndPayloads:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "path",
        [
            "review",
            "manifest",
            "metrics",
            "findings",
            "transactions",
            "pages/1",
            "memo",
        ],
    )
    async def test_intake_role_is_forbidden_from_all_review_endpoints(
        self, api_client: AsyncClient, path: str
    ):
        _override_auth(_make_reviewer(ReviewerRole.INTAKE))
        app_id = uuid.uuid4()
        resp = await api_client.get(f"/api/v1/applications/{app_id}/{path}")
        assert resp.status_code == 403
        assert resp.json()["error"]["code"] == "ERR_FORBIDDEN"

    @pytest.mark.asyncio
    async def test_underwriter_and_admin_can_fetch_full_review_package_and_subresources(
        self, api_client: AsyncClient
    ):
        now = datetime.now(UTC)
        creator_id = uuid.uuid4()
        app_id = uuid.uuid4()
        sub_id = uuid.uuid4()
        file_id = uuid.uuid4()
        prof_id = uuid.uuid4()
        run_id = uuid.uuid4()

        app_row = LoanApplication(
            id=app_id,
            external_ref="LL-INT-01",
            policy_profile_key="working_capital_small",
            status=str(ApplicationStatus.IN_REVIEW),
            business_name="Vanguard Retail LLP",
            applicant_name="Asha Nair",
            declared_pan="ABCDE1234F",
            declared_gstin=None,
            requested_amount=Decimal("800000.00"),
            requested_tenure_months=18,
            requested_interest_rate_annual=Decimal("0.180000"),
            declared_monthly_revenue=Decimal("400000.00"),
            declared_annual_turnover=Decimal("4800000.00"),
            declared_existing_emi_total=Decimal("10000.00"),
            loan_purpose="Inventory",
            created_by=creator_id,
            created_at=now,
            updated_at=now,
            submitted_at=now,
            decided_at=None,
        )
        prof = PolicyProfile(
            id=prof_id,
            profile_key="working_capital_small",
            version="1.0.0",
            name="Working capital small",
            content={},
            content_hash="b" * 64,
            is_active=True,
            loaded_at=now,
        )
        sub = Submission(
            id=sub_id,
            application_id=app_id,
            version_no=1,
            status="PROCESSED",
            set_checksum="a" * 64,
            file_count=1,
            page_count=1,
            uploaded_by=creator_id,
            created_at=now,
        )
        file_row = SubmissionFile(
            id=file_id,
            submission_id=sub_id,
            file_index=0,
            original_filename="bank.pdf",
            content_type="application/pdf",
            file_size_bytes=512,
            storage_key="k",
            file_checksum="a" * 64,
            status="VALID",
            declared_doc_type="BANK_STATEMENT",
            page_count=1,
            first_page_number=1,
            created_at=now,
        )
        run = AnalysisRun(
            id=run_id,
            application_id=app_id,
            submission_id=sub_id,
            thread_id=f"run:{run_id}",
            status=str(AnalysisRunStatus.AWAITING_DECISION),
            policy_profile_id=prof_id,
            prompt_versions={"splitter": "v1"},
            llm_provider="mock",
            llm_model="mock",
            risk_tier=2,
            tier_reasons=[{"source": "FINDING", "ref": "RULE", "tier": 2}],
            started_at=now,
            awaiting_decision_at=now,
            completed_at=None,
        )
        metric = AnalysisMetric(
            id=uuid.uuid4(),
            analysis_run_id=run_id,
            metric_key="verified_monthly_revenue",
            period=None,
            value=Decimal("390000.00"),
            unit="INR",
            details={},
        )
        finding = Finding(
            id=uuid.uuid4(),
            analysis_run_id=run_id,
            code="FND_SAMPLE",
            category="BANKING_BEHAVIOUR",
            severity="HIGH",
            source="RULE",
            title="Single bounce observed",
            description="One cheque bounce event.",
            citations=[{"page_number": 1}],
            values={},
            created_at=now,
        )
        page = SubmissionPage(
            id=uuid.uuid4(),
            submission_id=sub_id,
            page_number=1,
            file_id=file_id,
            page_in_file=1,
            page_text="HDFC BANK STATEMENT PAGE 1",
            char_count=27,
            has_text_layer=True,
            text_method="PDF_TEXT",
            detected_type="BANK_STATEMENT",
            confidence=Decimal("0.970"),
            method="RULE",
            signals={},
            document_id=None,
        )
        memo = CreditMemo(
            id=uuid.uuid4(),
            application_id=app_id,
            analysis_run_id=run_id,
            decision_id=None,
            version=1,
            content_markdown="# Credit Review Memo — Vanguard Retail LLP\n",
            content_hash="c" * 64,
            prompt_version=None,
            generated_at=now,
        )
        fake_app_view = SimpleNamespace(
            model_dump=lambda mode="json": {"id": str(app_id), "status": "IN_REVIEW"}
        )

        _override_auth(_make_reviewer(ReviewerRole.ADMIN))

        with (
            patch(
                "app.services.review_package.get_application_by_id", AsyncMock(return_value=app_row)
            ),
            patch(
                "app.services.review_package.list_runs_for_application",
                AsyncMock(return_value=[run]),
            ),
            patch(
                "app.services.review_package.list_submissions_for_application",
                AsyncMock(return_value=[sub]),
            ),
            patch("app.services.review_package.get_submission_by_id", AsyncMock(return_value=sub)),
            patch(
                "app.services.review_package.get_profile_by_id",
                AsyncMock(return_value=(prof, WC_SPEC)),
            ),
            patch(
                "app.services.review_package.get_application_view",
                AsyncMock(return_value=fake_app_view),
            ),
            patch(
                "app.services.review_package.list_metrics_for_run", AsyncMock(return_value=[metric])
            ),
            patch(
                "app.services.review_package.list_findings_for_run",
                AsyncMock(return_value=[finding]),
            ),
            patch(
                "app.services.review_package.list_documents_for_submission",
                AsyncMock(return_value=[]),
            ),
            patch(
                "app.services.review_package.list_pages_for_submission",
                AsyncMock(return_value=[page]),
            ),
            patch(
                "app.services.review_package.list_files_for_submission",
                AsyncMock(return_value=[file_row]),
            ),
            patch(
                "app.services.review_package.get_latest_memo_for_run", AsyncMock(return_value=memo)
            ),
            patch("app.services.review_package.get_submission_page", AsyncMock(return_value=page)),
            patch(
                "app.services.review_package.list_classified_transactions_page",
                AsyncMock(return_value=[]),
            ),
        ):
            r_review = await api_client.get(f"/api/v1/applications/{app_id}/review")
            assert r_review.status_code == 200
            assert r_review.json()["analysis_run"]["id"] == str(run_id)
            assert r_review.json()["memo_draft_markdown"].startswith("# Credit Review Memo")

            r_manifest = await api_client.get(f"/api/v1/applications/{app_id}/manifest")
            assert r_manifest.status_code == 200
            assert "missing_required_documents" in r_manifest.json()

            r_metrics = await api_client.get(f"/api/v1/applications/{app_id}/metrics")
            assert r_metrics.status_code == 200
            assert r_metrics.json()["metrics"][0]["metric_key"] == "verified_monthly_revenue"

            r_findings = await api_client.get(
                f"/api/v1/applications/{app_id}/findings?severity=HIGH&source=RULE"
            )
            assert r_findings.status_code == 200
            assert len(r_findings.json()["items"]) == 1

            r_txns = await api_client.get(
                f"/api/v1/applications/{app_id}/transactions?from=2026-01-01&to=2026-12-31&limit=25"
            )
            assert r_txns.status_code == 200
            assert r_txns.json() == {"items": [], "next_cursor": None}

            r_bad_limit = await api_client.get(
                f"/api/v1/applications/{app_id}/transactions?limit=201"
            )
            assert r_bad_limit.status_code == 422

            r_page = await api_client.get(f"/api/v1/applications/{app_id}/pages/1")
            assert r_page.status_code == 200
            assert r_page.json()["page_text"] == "HDFC BANK STATEMENT PAGE 1"
            assert r_page.json()["source_filename"] == "bank.pdf"

            r_memo = await api_client.get(f"/api/v1/applications/{app_id}/memo")
            assert r_memo.status_code == 200
            assert r_memo.json()["version"] == 1
            assert r_memo.json()["content_hash"] == "c" * 64

            r_unknown_run = await api_client.get(
                f"/api/v1/applications/{app_id}/review?analysis_run_id={uuid.uuid4()}"
            )
            assert r_unknown_run.status_code == 404
            assert r_unknown_run.json()["error"]["code"] == "ERR_NOT_FOUND"


class TestDecisionEndpointHTTP:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("role", [ReviewerRole.ADMIN, ReviewerRole.INTAKE])
    async def test_only_underwriter_role_may_submit_decision(
        self, api_client: AsyncClient, role: ReviewerRole
    ):
        _override_auth(_make_reviewer(role))
        resp = await api_client.post(
            f"/api/v1/applications/{uuid.uuid4()}/decision",
            json={
                "decision": "APPROVED",
                "comments": "Looks good",
                "analysis_run_id": str(uuid.uuid4()),
            },
        )
        assert resp.status_code == 403
        assert resp.json()["error"]["code"] == "ERR_FORBIDDEN"

    @pytest.mark.asyncio
    async def test_decision_endpoint_enforces_schema_validation_and_202_accept(
        self, api_client: AsyncClient
    ):
        creator_id = uuid.uuid4()
        uw = _make_reviewer(ReviewerRole.UNDERWRITER)
        _override_auth(uw)

        now = datetime.now(UTC)
        app_id = uuid.uuid4()
        sub_id = uuid.uuid4()
        prof_id = uuid.uuid4()
        run_id = uuid.uuid4()

        app_row = LoanApplication(
            id=app_id,
            external_ref="LL-DEC-01",
            policy_profile_key="working_capital_small",
            status=str(ApplicationStatus.IN_REVIEW),
            business_name="Decision Test Co",
            applicant_name="Vikram Rao",
            declared_pan="ABCDE1234F",
            declared_gstin=None,
            requested_amount=Decimal("600000.00"),
            requested_tenure_months=12,
            requested_interest_rate_annual=Decimal("0.180000"),
            declared_monthly_revenue=Decimal("300000.00"),
            declared_annual_turnover=Decimal("3600000.00"),
            declared_existing_emi_total=Decimal("5000.00"),
            loan_purpose="Working capital",
            created_by=creator_id,
            created_at=now,
            updated_at=now,
            submitted_at=now,
        )
        sub = Submission(
            id=sub_id,
            application_id=app_id,
            version_no=1,
            status="PROCESSED",
            set_checksum="a" * 64,
            file_count=1,
            page_count=1,
            uploaded_by=creator_id,
            created_at=now,
        )
        prof = PolicyProfile(
            id=prof_id,
            profile_key="working_capital_small",
            version="1.0.0",
            name="Working capital small",
            content={},
            content_hash="b" * 64,
            is_active=True,
            loaded_at=now,
        )
        run = AnalysisRun(
            id=run_id,
            application_id=app_id,
            submission_id=sub_id,
            thread_id=f"run:{run_id}",
            status=str(AnalysisRunStatus.AWAITING_DECISION),
            policy_profile_id=prof_id,
            prompt_versions={},
            risk_tier=3,
            tier_reasons=[],
            started_at=now,
            awaiting_decision_at=now,
        )

        # Extra body field rejected by strict Pydantic schema.
        r_extra = await api_client.post(
            f"/api/v1/applications/{app_id}/decision",
            json={
                "decision": "APPROVED",
                "comments": "ok",
                "analysis_run_id": str(run_id),
                "unexpected": 1,
            },
        )
        assert r_extra.status_code == 422

        with (
            patch(
                "app.services.decision_service.get_application_by_id_for_update",
                AsyncMock(return_value=app_row),
            ),
            patch(
                "app.services.decision_service.list_submissions_for_application",
                AsyncMock(return_value=[sub]),
            ),
            patch(
                "app.services.decision_service.list_runs_for_application",
                AsyncMock(return_value=[run]),
            ),
            patch(
                "app.services.decision_service.get_profile_by_id",
                AsyncMock(return_value=(prof, WC_SPEC)),
            ),
            patch("app.services.decision_service.enqueue_decision_resume") as resume_mock,
        ):
            r_stale = await api_client.post(
                f"/api/v1/applications/{app_id}/decision",
                json={
                    "decision": "APPROVED",
                    "comments": "ok",
                    "analysis_run_id": str(uuid.uuid4()),
                },
            )
            assert r_stale.status_code == 409
            assert r_stale.json()["error"]["code"] == "ERR_STALE_ANALYSIS"

            r_no_comments = await api_client.post(
                f"/api/v1/applications/{app_id}/decision",
                json={"decision": "APPROVED", "comments": "", "analysis_run_id": str(run_id)},
            )
            assert r_no_comments.status_code == 422
            assert r_no_comments.json()["error"]["code"] == "ERR_COMMENTS_REQUIRED"

            r_ok = await api_client.post(
                f"/api/v1/applications/{app_id}/decision",
                json={
                    "decision": "REJECTED",
                    "comments": "Verified FOIR exceeds threshold.",
                    "analysis_run_id": str(run_id),
                },
            )
            assert r_ok.status_code == 202
            assert r_ok.json() == {
                "status": "ACCEPTED",
                "application_id": str(app_id),
                "expected_status": "REJECTED",
            }
            resume_mock.assert_called_once()
