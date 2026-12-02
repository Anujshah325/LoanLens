"""Unit and HTTP tests for Loan Applications API & Service (M03, P1-04)."""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError

from app.api.deps import get_current_reviewer
from app.core.database import get_db
from app.core.errors import PolicyProfileNotFoundError
from app.domain.enums import (
    AnalysisRunStatus,
    ApplicationStatus,
    AuditEventType,
    DecisionType,
    ReviewerRole,
    SubmissionStatus,
)
from app.engine.policy import IntRange, MoneyRange, PolicyProfileSpec
from app.main import app
from app.repositories.analysis_repo import AnalysisRun
from app.repositories.applications_repo import (
    LoanApplication,
    get_application_by_id_for_update,
    list_applications,
)
from app.repositories.decisions_repo import Decision
from app.repositories.reviewers_repo import Reviewer
from app.repositories.submissions_repo import Submission
from app.services import application_service
from app.services.application_service import (
    ALLOWED_TRANSITIONS,
    _emit_status_webhook,
    transition,
)
from app.services.audit_service import Actor


def _make_reviewer(role: ReviewerRole = ReviewerRole.INTAKE) -> Reviewer:
    return Reviewer(
        id=uuid.uuid4(),
        display_name=f"rev-{role.lower()}",
        email=f"{role.lower()}@example.com",
        role=str(role),
        api_key_prefix="ll_test_pref",
        api_key_hash="0" * 64,
        is_active=True,
        created_at=datetime.now(UTC),
    )


def _make_spec(
    *,
    profile_key: str = "working_capital_small",
    min_ticket: str = "200000.00",
    max_ticket: str = "2500000.00",
    min_tenure: int = 6,
    max_tenure: int = 36,
) -> MagicMock:
    spec = MagicMock(spec=PolicyProfileSpec)
    spec.profile_key = profile_key
    spec.ticket_size = MoneyRange(min=Decimal(min_ticket), max=Decimal(max_ticket))
    spec.tenure_months = IntRange(min=min_tenure, max=max_tenure)
    return spec


def _make_app_row(
    *,
    created_by: uuid.UUID,
    status: ApplicationStatus = ApplicationStatus.DRAFT,
    external_ref: str | None = "REF-001",
    created_at: datetime | None = None,
) -> LoanApplication:
    now = created_at or datetime.now(UTC)
    return LoanApplication(
        id=uuid.uuid4(),
        external_ref=external_ref,
        policy_profile_key="working_capital_small",
        status=str(status),
        business_name="Acme Traders Pvt Ltd",
        applicant_name="Ramesh Kumar",
        declared_pan="ABCDE1234F",
        declared_gstin="27ABCDE1234F1Z5",
        requested_amount=Decimal("1000000.00"),
        requested_tenure_months=12,
        requested_interest_rate_annual=Decimal("0.145000"),
        declared_monthly_revenue=Decimal("500000.00"),
        declared_annual_turnover=Decimal("6000000.00"),
        declared_existing_emi_total=Decimal("25000.00"),
        loan_purpose="Working capital expansion",
        created_by=created_by,
        created_at=now,
        updated_at=now,
        submitted_at=now if status != ApplicationStatus.DRAFT else None,
        decided_at=(
            now
            if status in {ApplicationStatus.REFERRED_FOR_SANCTION, ApplicationStatus.REJECTED}
            else None
        ),
    )


def _valid_create_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "external_ref": "EXT-2026-001",
        "policy_profile_key": "working_capital_small",
        "business_name": "Acme Traders Pvt Ltd",
        "applicant_name": "Ramesh Kumar",
        "declared_pan": "abcde1234f",
        "declared_gstin": "27ABCDE1234F1Z5",
        "requested_amount": "1000000.00",
        "requested_tenure_months": 12,
        "requested_interest_rate_annual": "0.145000",
        "declared_monthly_revenue": "500000.00",
        "declared_annual_turnover": "6000000.00",
        "declared_existing_emi_total": "25000.00",
        "loan_purpose": "Inventory purchase",
    }
    payload.update(overrides)
    return payload


def _mock_db() -> AsyncMock:
    db = AsyncMock()
    db.add = MagicMock()
    return db


def _override_client(reviewer: Reviewer, db: AsyncMock) -> AsyncClient:
    app.dependency_overrides[get_current_reviewer] = lambda: reviewer
    app.dependency_overrides[get_db] = lambda: db
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


@pytest.mark.asyncio
async def test_create_application_success_and_audit():
    intake = _make_reviewer(ReviewerRole.INTAKE)
    db = _mock_db()
    spec = _make_spec()
    try:
        with (
            patch(
                "app.services.application_service.get_active_profile",
                AsyncMock(return_value=(MagicMock(), spec)),
            ),
            patch(
                "app.services.application_service.get_application_by_external_ref",
                AsyncMock(return_value=None),
            ),
            patch(
                "app.services.application_service.insert_application",
                AsyncMock(side_effect=lambda _s, row: row),
            ),
            patch("app.services.application_service.append_event", AsyncMock()) as mock_audit,
        ):
            async with _override_client(intake, db) as client:
                resp = await client.post("/api/v1/applications", json=_valid_create_payload())

        assert resp.status_code == 201
        body = resp.json()
        assert body["status"] == "DRAFT"
        assert body["declared_pan"] == "ABCDE1234F"
        assert body["requested_amount"] == "1000000.00"
        assert body["requested_interest_rate_annual"] == "0.145000"
        assert body["created_by"] == str(intake.id)
        db.commit.assert_awaited_once()
        mock_audit.assert_awaited_once()
        assert mock_audit.call_args.kwargs["event_type"] == AuditEventType.APPLICATION_CREATED
        assert (
            mock_audit.call_args.kwargs["payload"]["declared"]["requested_amount"]
            == "1000000.00"
        )
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_overrides",
    [
        {"requested_amount": 1000000.0},
        {"declared_monthly_revenue": 500000.5},
        {"requested_amount": "-100.00"},
        {"declared_monthly_revenue": "-1.00"},
        {"declared_pan": "BADPAN"},
        {"declared_gstin": "27ZZZZZ1234F1Z5"},
        {"requested_interest_rate_annual": "1.200000"},
    ],
)
async def test_create_application_rejects_invalid_payloads(bad_overrides: dict[str, object]):
    intake = _make_reviewer(ReviewerRole.INTAKE)
    db = _mock_db()
    try:
        async with _override_client(intake, db) as client:
            resp = await client.post(
                "/api/v1/applications", json=_valid_create_payload(**bad_overrides)
            )
        assert resp.status_code == 422
        assert resp.json()["error"]["code"] == "ERR_VALIDATION"
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_create_application_policy_profile_bounds_and_unknown_profile():
    admin = _make_reviewer(ReviewerRole.ADMIN)
    db = _mock_db()
    spec = _make_spec(min_ticket="200000.00", max_ticket="2500000.00", min_tenure=6, max_tenure=36)
    try:
        with patch(
            "app.services.application_service.get_active_profile",
            AsyncMock(return_value=(MagicMock(), spec)),
        ):
            async with _override_client(admin, db) as client:
                low_amt = await client.post(
                    "/api/v1/applications",
                    json=_valid_create_payload(requested_amount="150000.00"),
                )
                high_amt = await client.post(
                    "/api/v1/applications",
                    json=_valid_create_payload(requested_amount="3000000.00"),
                )
                bad_tenure = await client.post(
                    "/api/v1/applications",
                    json=_valid_create_payload(requested_tenure_months=48),
                )

        assert low_amt.status_code == 422
        assert low_amt.json()["error"]["code"] == "ERR_TICKET_OUT_OF_RANGE"
        assert low_amt.json()["error"]["details"]["field"] == "requested_amount"
        assert high_amt.status_code == 422
        assert high_amt.json()["error"]["code"] == "ERR_TICKET_OUT_OF_RANGE"
        assert bad_tenure.status_code == 422
        assert bad_tenure.json()["error"]["code"] == "ERR_TICKET_OUT_OF_RANGE"
        assert bad_tenure.json()["error"]["details"]["field"] == "requested_tenure_months"

        with patch(
            "app.services.application_service.get_active_profile",
            AsyncMock(side_effect=PolicyProfileNotFoundError("Profile 'missing' not found.")),
        ):
            async with _override_client(admin, db) as client:
                missing = await client.post(
                    "/api/v1/applications",
                    json=_valid_create_payload(policy_profile_key="missing"),
                )
        assert missing.status_code == 422
        assert missing.json()["error"]["code"] == "ERR_POLICY_PROFILE_NOT_FOUND"
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_create_application_duplicate_external_ref_returns_409():
    intake = _make_reviewer(ReviewerRole.INTAKE)
    db = _mock_db()
    spec = _make_spec()
    existing = _make_app_row(created_by=intake.id, external_ref="EXT-2026-001")
    try:
        with (
            patch(
                "app.services.application_service.get_active_profile",
                AsyncMock(return_value=(MagicMock(), spec)),
            ),
            patch(
                "app.services.application_service.get_application_by_external_ref",
                AsyncMock(return_value=existing),
            ),
        ):
            async with _override_client(intake, db) as client:
                resp = await client.post("/api/v1/applications", json=_valid_create_payload())
        assert resp.status_code == 409
        assert resp.json()["error"]["code"] == "ERR_DUPLICATE_EXTERNAL_REF"

        with (
            patch(
                "app.services.application_service.get_active_profile",
                AsyncMock(return_value=(MagicMock(), spec)),
            ),
            patch(
                "app.services.application_service.get_application_by_external_ref",
                AsyncMock(return_value=None),
            ),
            patch(
                "app.services.application_service.insert_application",
                AsyncMock(
                    side_effect=IntegrityError(
                        "dup",
                        {},
                        Exception(
                            'duplicate key value violates unique constraint '
                            '"uq_loan_applications_external_ref"'
                        ),
                    )
                ),
            ),
        ):
            async with _override_client(intake, db) as client:
                race = await client.post("/api/v1/applications", json=_valid_create_payload())
        assert race.status_code == 409
        assert race.json()["error"]["code"] == "ERR_DUPLICATE_EXTERNAL_REF"
        db.rollback.assert_awaited_once()
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_other_integrity_errors_are_not_reported_as_duplicate_ref():
    """A foreign-key/CHECK violation must not be disguised as ERR_DUPLICATE_EXTERNAL_REF."""
    intake = _make_reviewer(ReviewerRole.INTAKE)
    db = _mock_db()
    fk_error = IntegrityError(
        "fk", {}, Exception('violates foreign key constraint "loan_applications_created_by_fkey"')
    )
    try:
        with (
            patch(
                "app.services.application_service.get_active_profile",
                AsyncMock(return_value=(MagicMock(), _make_spec())),
            ),
            patch(
                "app.services.application_service.get_application_by_external_ref",
                AsyncMock(return_value=None),
            ),
            patch(
                "app.services.application_service.insert_application",
                AsyncMock(side_effect=fk_error),
            ),
        ):
            app.dependency_overrides[get_current_reviewer] = lambda: intake
            app.dependency_overrides[get_db] = lambda: db
            # raise_app_exceptions=False: see the 500 response a real caller gets.
            transport = ASGITransport(app=app, raise_app_exceptions=False)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                resp = await client.post("/api/v1/applications", json=_valid_create_payload())
        assert resp.status_code == 500
        assert resp.json()["error"]["code"] == "ERR_INTERNAL"
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_underwriter_cannot_create_patch_or_retry():
    uw = _make_reviewer(ReviewerRole.UNDERWRITER)
    db = _mock_db()
    app_id = uuid.uuid4()
    try:
        async with _override_client(uw, db) as client:
            c_resp = await client.post("/api/v1/applications", json=_valid_create_payload())
            p_resp = await client.patch(
                f"/api/v1/applications/{app_id}", json={"loan_purpose": "x"}
            )
            r_resp = await client.post(f"/api/v1/applications/{app_id}/retry")

        assert c_resp.status_code == 403
        assert p_resp.status_code == 403
        assert r_resp.status_code == 403
    finally:
        app.dependency_overrides.clear()


_ALL_TRANSITION_PAIRS = [
    (src, dst) for src in ApplicationStatus for dst in ApplicationStatus
]


@pytest.mark.asyncio
@pytest.mark.parametrize("src,dst", _ALL_TRANSITION_PAIRS)
async def test_transition_matrix_exhaustive(src: ApplicationStatus, dst: ApplicationStatus):
    db = _mock_db()
    actor = Actor.system("test")
    row = _make_app_row(created_by=uuid.uuid4(), status=src)
    prior_submitted = row.submitted_at
    is_allowed = dst in ALLOWED_TRANSITIONS[src]

    with patch(
        "app.services.application_service.get_application_by_id_for_update",
        AsyncMock(return_value=row),
    ) as mock_for_update:
        if is_allowed:
            updated = await transition(db, row.id, dst, actor=actor, reason="test")
            assert updated.status == str(dst)
            db.flush.assert_awaited_once()
            if dst == ApplicationStatus.SUBMITTED and prior_submitted is None:
                assert updated.submitted_at is not None
            if dst in {ApplicationStatus.REFERRED_FOR_SANCTION, ApplicationStatus.REJECTED}:
                assert updated.decided_at is not None
        else:
            with pytest.raises(application_service.InvalidStateError):
                await transition(db, row.id, dst, actor=actor, reason="test")
            db.flush.assert_not_awaited()
        mock_for_update.assert_awaited_once_with(db, row.id)


@pytest.mark.asyncio
async def test_transition_missing_application_raises_not_found():
    db = _mock_db()
    with patch(
        "app.services.application_service.get_application_by_id_for_update",
        AsyncMock(return_value=None),
    ):
        with pytest.raises(application_service.NotFoundError):
            await transition(
                db,
                uuid.uuid4(),
                ApplicationStatus.SUBMITTED,
                actor=Actor.system("test"),
                reason="test",
            )


@pytest.mark.asyncio
async def test_repo_for_update_and_in_review_priority_sql():
    executed_stmts: list[object] = []

    async def _capture_exec(stmt):
        executed_stmts.append(stmt)
        res = MagicMock()
        res.scalar_one_or_none.return_value = None
        res.all.return_value = []
        return res

    db = AsyncMock()
    db.execute = _capture_exec

    await get_application_by_id_for_update(db, uuid.uuid4())
    for_update_sql = str(
        executed_stmts[0].compile(dialect=postgresql.dialect())  # type: ignore[union-attr]
    )
    assert "FOR UPDATE" in for_update_sql

    await list_applications(
        db,
        status=str(ApplicationStatus.IN_REVIEW),
        min_tier=2,
        limit=10,
    )
    list_sql = str(
        executed_stmts[1].compile(dialect=postgresql.dialect())  # type: ignore[union-attr]
    )
    assert "DISTINCT ON" in list_sql
    assert "coalesce" in list_sql.lower()
    assert "risk_tier" in list_sql
    assert "DESC" in list_sql
    assert "loan_applications.created_at ASC" in list_sql


@pytest.mark.asyncio
async def test_get_application_visibility_and_nested_read_model():
    intake_owner = _make_reviewer(ReviewerRole.INTAKE)
    intake_other = _make_reviewer(ReviewerRole.INTAKE)
    underwriter = _make_reviewer(ReviewerRole.UNDERWRITER)
    app_row = _make_app_row(
        created_by=intake_owner.id, status=ApplicationStatus.REFERRED_FOR_SANCTION
    )
    sub = Submission(
        id=uuid.uuid4(),
        application_id=app_row.id,
        version_no=2,
        status=str(SubmissionStatus.PROCESSED),
        file_count=3,
        page_count=18,
        uploaded_by=intake_owner.id,
        created_at=datetime.now(UTC),
    )
    run = AnalysisRun(
        id=uuid.uuid4(),
        application_id=app_row.id,
        submission_id=sub.id,
        thread_id="thr-1",
        status=str(AnalysisRunStatus.COMPLETED),
        policy_profile_id=uuid.uuid4(),
        prompt_versions={},
        risk_tier=3,
        started_at=datetime.now(UTC),
    )
    dec = Decision(
        id=uuid.uuid4(),
        application_id=app_row.id,
        analysis_run_id=run.id,
        decision=str(DecisionType.APPROVED),
        reviewer_id=underwriter.id,
        decided_at=datetime.now(UTC),
        resulting_status=str(ApplicationStatus.REFERRED_FOR_SANCTION),
    )
    db = _mock_db()
    try:
        with (
            patch(
                "app.services.application_service.get_application_by_id",
                AsyncMock(return_value=app_row),
            ),
            patch(
                "app.services.application_service.get_latest_submissions_for_apps",
                AsyncMock(return_value={app_row.id: sub}),
            ),
            patch(
                "app.services.application_service.get_latest_runs_for_apps",
                AsyncMock(return_value={app_row.id: run}),
            ),
            patch(
                "app.services.application_service.get_decisions_for_apps",
                AsyncMock(return_value={app_row.id: dec}),
            ),
        ):
            async with _override_client(intake_other, db) as client:
                other_resp = await client.get(f"/api/v1/applications/{app_row.id}")
            assert other_resp.status_code == 404

            async with _override_client(underwriter, db) as client:
                uw_resp = await client.get(f"/api/v1/applications/{app_row.id}")
            assert uw_resp.status_code == 200
            body = uw_resp.json()
            assert body["latest_submission"]["version_no"] == 2
            assert body["latest_submission"]["page_count"] == 18
            assert body["current_analysis_run"]["risk_tier"] == 3
            assert body["decision"]["decision"] == "APPROVED"
            assert body["decision"]["reviewer_id"] == str(underwriter.id)
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_list_applications_intake_scope_and_in_review_cursor():
    intake = _make_reviewer(ReviewerRole.INTAKE)
    uw = _make_reviewer(ReviewerRole.UNDERWRITER)
    db = _mock_db()
    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    app1 = _make_app_row(created_by=intake.id, status=ApplicationStatus.IN_REVIEW, created_at=t0)
    app2 = _make_app_row(
        created_by=intake.id,
        status=ApplicationStatus.IN_REVIEW,
        external_ref="REF-002",
        created_at=t0 + timedelta(minutes=5),
    )

    try:
        with (
            patch(
                "app.services.application_service.list_applications",
                AsyncMock(return_value=[(app1, 4), (app2, 2)]),
            ) as mock_list,
            patch(
                "app.services.application_service.get_latest_submissions_for_apps",
                AsyncMock(return_value={}),
            ),
            patch(
                "app.services.application_service.get_latest_runs_for_apps",
                AsyncMock(return_value={}),
            ),
            patch(
                "app.services.application_service.get_decisions_for_apps",
                AsyncMock(return_value={}),
            ),
        ):
            async with _override_client(intake, db) as client:
                resp = await client.get("/api/v1/applications?status=IN_REVIEW&limit=1")
            assert resp.status_code == 200
            assert mock_list.call_args.kwargs["created_by"] == intake.id
            data = resp.json()
            assert len(data["items"]) == 1
            assert data["next_cursor"] == f"4|2026-01-01T00:00:00Z|{app1.id}"

            async with _override_client(uw, db) as client:
                uw_resp = await client.get(
                    "/api/v1/applications",
                    params={
                        "status": "IN_REVIEW",
                        "min_tier": 2,
                        "cursor": data["next_cursor"],
                    },
                )
            assert uw_resp.status_code == 200
            assert mock_list.call_args.kwargs["created_by"] is None
            assert mock_list.call_args.kwargs["cursor_tier"] == 4
            assert mock_list.call_args.kwargs["min_tier"] == 2

            async with _override_client(uw, db) as client:
                bad_cursor = await client.get("/api/v1/applications?cursor=not-a-cursor")
            assert bad_cursor.status_code == 422
            assert bad_cursor.json()["error"]["code"] == "ERR_VALIDATION"
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_patch_application_draft_validation_and_state_guard():
    intake = _make_reviewer(ReviewerRole.INTAKE)
    db = _mock_db()
    draft_app = _make_app_row(created_by=intake.id, status=ApplicationStatus.DRAFT)
    submitted_app = _make_app_row(created_by=intake.id, status=ApplicationStatus.SUBMITTED)
    spec = _make_spec()

    try:
        with (
            patch(
                "app.services.application_service.get_application_by_id",
                AsyncMock(return_value=draft_app),
            ),
            patch(
                "app.services.application_service.get_active_profile",
                AsyncMock(return_value=(MagicMock(), spec)),
            ),
            patch(
                "app.services.application_service.get_latest_submissions_for_apps",
                AsyncMock(return_value={}),
            ),
            patch(
                "app.services.application_service.get_latest_runs_for_apps",
                AsyncMock(return_value={}),
            ),
            patch(
                "app.services.application_service.get_decisions_for_apps",
                AsyncMock(return_value={}),
            ),
        ):
            async with _override_client(intake, db) as client:
                ok_resp = await client.patch(
                    f"/api/v1/applications/{draft_app.id}",
                    json={"requested_amount": "1200000.00", "loan_purpose": "Updated purpose"},
                )
                mismatch_resp = await client.patch(
                    f"/api/v1/applications/{draft_app.id}",
                    json={"declared_gstin": "27ZZZZZ1234F1Z5"},
                )
                range_resp = await client.patch(
                    f"/api/v1/applications/{draft_app.id}",
                    json={"requested_amount": "5000000.00"},
                )

        assert ok_resp.status_code == 200
        assert ok_resp.json()["requested_amount"] == "1200000.00"
        assert ok_resp.json()["loan_purpose"] == "Updated purpose"
        assert mismatch_resp.status_code == 422
        assert mismatch_resp.json()["error"]["code"] == "ERR_VALIDATION"
        assert mismatch_resp.json()["error"]["details"]["field"] == "declared_gstin"
        assert range_resp.status_code == 422
        assert range_resp.json()["error"]["code"] == "ERR_TICKET_OUT_OF_RANGE"

        with patch(
            "app.services.application_service.get_application_by_id",
            AsyncMock(return_value=submitted_app),
        ):
            async with _override_client(intake, db) as client:
                locked = await client.patch(
                    f"/api/v1/applications/{submitted_app.id}",
                    json={"loan_purpose": "No longer editable"},
                )
        assert locked.status_code == 409
        assert locked.json()["error"]["code"] == "ERR_INVALID_STATE"
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_retry_application_success_and_guards():
    intake = _make_reviewer(ReviewerRole.INTAKE)
    db = _mock_db()
    failed_app = _make_app_row(created_by=intake.id, status=ApplicationStatus.FAILED)
    draft_app = _make_app_row(created_by=intake.id, status=ApplicationStatus.DRAFT)
    sub = _make_submission(failed_app.id, intake.id, SubmissionStatus.FAILED)
    sub.failure_code = "ERR_NO_VALID_FILES"

    try:
        with (
            _patch_app_lookups(failed_app),
            patch(
                "app.services.application_service.list_submissions_for_application",
                AsyncMock(return_value=[sub]),
            ),
            patch(
                "app.services.application_service.get_submission_for_update",
                AsyncMock(return_value=sub),
            ),
            patch(
                "app.services.application_service.enqueue_submission_processing"
            ) as mock_enqueue,
            patch("app.services.application_service.enqueue_analysis") as mock_analysis,
        ):
            async with _override_client(intake, db) as client:
                resp = await client.post(f"/api/v1/applications/{failed_app.id}/retry")

        assert resp.status_code == 202
        assert resp.json() == {
            "status": "ACCEPTED",
            "application_id": str(failed_app.id),
            "submission_id": str(sub.id),
        }
        assert failed_app.status == str(ApplicationStatus.PROCESSING)
        # Ingestion only runs RECEIVED/PROCESSING submissions, so a FAILED one is reset.
        assert sub.status == str(SubmissionStatus.RECEIVED)
        assert sub.failure_code is None
        db.commit.assert_awaited_once()
        mock_enqueue.assert_called_once_with(sub.id)
        mock_analysis.assert_not_called()

        failed_app.status = str(ApplicationStatus.FAILED)
        with (
            _patch_app_lookups(failed_app),
            patch(
                "app.services.application_service.list_submissions_for_application",
                AsyncMock(return_value=[]),
            ),
        ):
            async with _override_client(intake, db) as client:
                no_sub = await client.post(f"/api/v1/applications/{failed_app.id}/retry")
        assert no_sub.status_code == 409
        assert no_sub.json()["error"]["code"] == "ERR_INVALID_STATE"

        with _patch_app_lookups(draft_app):
            async with _override_client(intake, db) as client:
                bad_state = await client.post(f"/api/v1/applications/{draft_app.id}/retry")
        assert bad_state.status_code == 409
        assert bad_state.json()["error"]["code"] == "ERR_INVALID_STATE"
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_retry_reruns_analysis_only_for_processed_submission_and_skips_open_upload():
    intake = _make_reviewer(ReviewerRole.INTAKE)
    db = _mock_db()
    failed_app = _make_app_row(created_by=intake.id, status=ApplicationStatus.FAILED)
    open_sub = _make_submission(failed_app.id, intake.id, SubmissionStatus.PENDING_UPLOAD, 2)
    processed = _make_submission(failed_app.id, intake.id, SubmissionStatus.PROCESSED, 1)

    try:
        with (
            _patch_app_lookups(failed_app),
            patch(
                "app.services.application_service.list_submissions_for_application",
                AsyncMock(return_value=[open_sub, processed]),
            ),
            patch(
                "app.services.application_service.get_submission_for_update",
                AsyncMock(return_value=processed),
            ) as lock_sub,
            patch(
                "app.services.application_service.enqueue_submission_processing"
            ) as mock_ingest,
            patch("app.services.application_service.enqueue_analysis") as mock_analysis,
        ):
            async with _override_client(intake, db) as client:
                resp = await client.post(f"/api/v1/applications/{failed_app.id}/retry")

        assert resp.status_code == 202
        assert resp.json()["submission_id"] == str(processed.id)
        lock_sub.assert_awaited_once_with(db, processed.id)
        assert processed.status == str(SubmissionStatus.PROCESSED)
        mock_analysis.assert_called_once_with(processed.id)
        mock_ingest.assert_not_called()
    finally:
        app.dependency_overrides.clear()


def _make_submission(
    application_id: uuid.UUID,
    uploaded_by: uuid.UUID,
    status: SubmissionStatus,
    version_no: int = 1,
) -> Submission:
    return Submission(
        id=uuid.uuid4(),
        application_id=application_id,
        version_no=version_no,
        status=str(status),
        file_count=1,
        uploaded_by=uploaded_by,
        created_at=datetime.now(UTC),
    )


def _patch_app_lookups(app_row: LoanApplication):
    from contextlib import ExitStack

    stack = ExitStack()
    for name in ("get_application_by_id", "get_application_by_id_for_update"):
        stack.enter_context(
            patch(f"app.services.application_service.{name}", AsyncMock(return_value=app_row))
        )
    return stack


@pytest.mark.asyncio
async def test_emit_status_webhook_signs_and_never_raises():
    app_row = _make_app_row(created_by=uuid.uuid4(), status=ApplicationStatus.IN_REVIEW)
    mock_post = AsyncMock(side_effect=RuntimeError("network down"))
    mock_client = MagicMock()
    mock_client.__aenter__ = AsyncMock(return_value=MagicMock(post=mock_post))
    mock_client.__aexit__ = AsyncMock(return_value=None)

    with (
        patch.object(application_service.settings, "WEBHOOK_URL", "https://hooks.example.com/ll"),
        patch.object(application_service.settings, "WEBHOOK_SECRET", "top-secret"),
        patch("httpx.AsyncClient", return_value=mock_client),
    ):
        await _emit_status_webhook(app_row, risk_tier=2)

    mock_post.assert_awaited_once()
    headers = mock_post.call_args.kwargs["headers"]
    assert headers["X-LoanLens-Signature"].startswith("sha256=")
