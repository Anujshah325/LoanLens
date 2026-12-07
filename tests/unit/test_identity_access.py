"""Unit and HTTP tests for Identity & Access (M02, P0-03)."""

import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import Depends, FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import IntegrityError

from app.api.deps import get_current_reviewer, require_role
from app.api.errors import register_error_handlers
from app.api.routers.admin import router as admin_router
from app.api.routers.audit import router as audit_v2_router
from app.api.routers.reviews import router as reviews_router
from app.api.routers.submissions import router as submissions_router
from app.core.config import Settings
from app.core.database import get_db
from app.core.errors import ForbiddenError, InvalidApiKeyError, InvalidStateError
from app.domain.enums import AuditEventType, ReviewerRole
from app.repositories.reviewers_repo import Reviewer
from app.services.audit_service import Actor
from app.services.reviewer_service import (
    authenticate,
    bootstrap_admin_if_needed,
    check_segregation_of_duties,
    create_reviewer,
    deactivate_reviewer,
    generate_api_key,
    hash_api_key,
    issue_dev_operator_session,
    rotate_key,
)
from tests.unit.test_config_llm import _BASE_KWARGS


def _make_reviewer(
    *,
    role: ReviewerRole = ReviewerRole.ADMIN,
    is_active: bool = True,
    key: str | None = None,
    last_used_at: datetime | None = None,
) -> tuple[Reviewer, str]:
    plaintext, prefix, key_hash = generate_api_key()
    if key is not None:
        plaintext = key
        prefix = key[:12]
        key_hash = hash_api_key(key)
    rev = Reviewer(
        id=uuid.uuid4(),
        display_name=f"test-{role.lower()}",
        email=f"{role.lower()}@example.com",
        role=str(role),
        api_key_prefix=prefix,
        api_key_hash=key_hash,
        is_active=is_active,
        created_at=datetime.now(UTC),
        last_used_at=last_used_at,
    )
    return rev, plaintext


def _mock_db() -> AsyncMock:
    db = AsyncMock()
    db.add = MagicMock()

    @asynccontextmanager
    async def _begin_nested():
        yield

    db.begin_nested = _begin_nested
    return db


def test_generate_api_key_format():
    key, prefix, key_hash = generate_api_key()
    assert key.startswith("ll_")
    assert len(key) == 43
    assert prefix == key[:12]
    assert len(key_hash) == 64
    assert hash_api_key(key) == key_hash


@pytest.mark.asyncio
async def test_authenticate_rejects_unknown_wrong_and_inactive_keys():
    db = _mock_db()
    rev, key = _make_reviewer(role=ReviewerRole.UNDERWRITER, is_active=True)

    # Unknown key
    with patch(
        "app.services.reviewer_service.get_reviewer_by_prefix",
        new_callable=AsyncMock,
        return_value=None,
    ):
        with pytest.raises(InvalidApiKeyError):
            await authenticate(db, "ll_unknown_key_12345678901234567890")

    # Wrong key with matching prefix
    with patch(
        "app.services.reviewer_service.get_reviewer_by_prefix",
        new_callable=AsyncMock,
        return_value=rev,
    ):
        with pytest.raises(InvalidApiKeyError):
            await authenticate(db, key[:12] + "wrong_suffix_123456789012345678")

    # Inactive reviewer
    rev.is_active = False
    with patch(
        "app.services.reviewer_service.get_reviewer_by_prefix",
        new_callable=AsyncMock,
        return_value=rev,
    ):
        with pytest.raises(InvalidApiKeyError):
            await authenticate(db, key)


@pytest.mark.asyncio
async def test_authenticate_throttles_last_used_at():
    db = _mock_db()
    recent = datetime.now(UTC) - timedelta(seconds=10)
    rev, key = _make_reviewer(last_used_at=recent)

    with patch(
        "app.services.reviewer_service.get_reviewer_by_prefix",
        new_callable=AsyncMock,
        return_value=rev,
    ):
        authed = await authenticate(db, key)

    assert authed is rev
    db.commit.assert_not_awaited()

    # Stale last_used_at triggers update + commit
    rev.last_used_at = datetime.now(UTC) - timedelta(minutes=2)
    with patch(
        "app.services.reviewer_service.get_reviewer_by_prefix",
        new_callable=AsyncMock,
        return_value=rev,
    ):
        await authenticate(db, key)

    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_create_rotate_and_deactivate_emit_audit_without_secrets():
    db = _mock_db()
    actor = Actor.system("test")

    with (
        patch("app.services.reviewer_service.insert_reviewer", new_callable=AsyncMock),
        patch("app.services.reviewer_service.append_event", new_callable=AsyncMock) as mock_audit,
    ):
        reviewer, key = await create_reviewer(
            db,
            actor=actor,
            display_name="Anita",
            email="anita@example.com",
            role=ReviewerRole.UNDERWRITER,
        )

    assert key.startswith("ll_")
    assert reviewer.api_key_prefix == key[:12]
    assert reviewer.api_key_hash == hash_api_key(key)
    mock_audit.assert_awaited_once()
    audit_kwargs = mock_audit.call_args.kwargs
    assert audit_kwargs["event_type"] == AuditEventType.REVIEWER_CREATED
    assert key not in str(audit_kwargs["payload"])
    assert reviewer.api_key_hash not in str(audit_kwargs["payload"])

    # Rotation replaces prefix+hash immediately
    old_hash = reviewer.api_key_hash
    with (
        patch(
            "app.services.reviewer_service.get_reviewer_by_id",
            new_callable=AsyncMock,
            return_value=reviewer,
        ),
        patch("app.services.reviewer_service.append_event", new_callable=AsyncMock) as mock_audit,
    ):
        _, new_key = await rotate_key(db, actor=actor, reviewer_id=reviewer.id)

    assert new_key != key
    assert reviewer.api_key_hash != old_hash
    assert reviewer.api_key_hash == hash_api_key(new_key)
    assert mock_audit.call_args.kwargs["event_type"] == AuditEventType.API_KEY_ROTATED
    assert new_key not in str(mock_audit.call_args.kwargs["payload"])


@pytest.mark.asyncio
async def test_last_admin_cannot_be_deactivated():
    db = _mock_db()
    admin, _ = _make_reviewer(role=ReviewerRole.ADMIN)

    with (
        patch(
            "app.services.reviewer_service.get_reviewer_by_id",
            new_callable=AsyncMock,
            return_value=admin,
        ),
        patch(
            "app.services.reviewer_service.count_active_admins",
            new_callable=AsyncMock,
            return_value=0,
        ),
    ):
        with pytest.raises(InvalidStateError, match="last active ADMIN"):
            await deactivate_reviewer(db, actor=Actor.system("test"), reviewer_id=admin.id)

    # Succeeds when another active admin exists
    with (
        patch(
            "app.services.reviewer_service.get_reviewer_by_id",
            new_callable=AsyncMock,
            return_value=admin,
        ),
        patch(
            "app.services.reviewer_service.count_active_admins",
            new_callable=AsyncMock,
            return_value=1,
        ),
        patch("app.services.reviewer_service.append_event", new_callable=AsyncMock) as mock_audit,
    ):
        res = await deactivate_reviewer(db, actor=Actor.system("test"), reviewer_id=admin.id)

    assert res.is_active is False
    assert res.deactivated_at is not None
    assert mock_audit.call_args.kwargs["event_type"] == AuditEventType.REVIEWER_DEACTIVATED


@pytest.mark.asyncio
async def test_bootstrap_admin_is_idempotent():
    db = _mock_db()
    bootstrap_key = "test-key-not-secret-0000000000000000000000"

    # Creates admin when none exists
    with (
        patch(
            "app.services.reviewer_service.count_active_admins",
            new_callable=AsyncMock,
            return_value=0,
        ),
        patch("app.services.reviewer_service.insert_reviewer", new_callable=AsyncMock) as mock_ins,
        patch("app.services.reviewer_service.append_event", new_callable=AsyncMock) as mock_audit,
    ):
        created = await bootstrap_admin_if_needed(db, bootstrap_key)

    assert created is not None
    assert created.role == "ADMIN"
    assert created.display_name == "bootstrap-admin"
    mock_ins.assert_awaited_once()
    assert mock_audit.call_args.kwargs["actor"] == Actor.system("bootstrap")

    # Idempotent when an active admin already exists
    with (
        patch(
            "app.services.reviewer_service.count_active_admins",
            new_callable=AsyncMock,
            return_value=1,
        ),
        patch("app.services.reviewer_service.insert_reviewer", new_callable=AsyncMock) as mock_ins,
    ):
        second = await bootstrap_admin_if_needed(db, bootstrap_key)

    assert second is None
    mock_ins.assert_not_awaited()


def test_segregation_of_duties():
    creator_id = uuid.uuid4()
    uw, _ = _make_reviewer(role=ReviewerRole.UNDERWRITER)
    admin, _ = _make_reviewer(role=ReviewerRole.ADMIN)

    check_segregation_of_duties(uw, creator_id)

    with pytest.raises(ForbiddenError):
        check_segregation_of_duties(uw, uw.id)
    with pytest.raises(ForbiddenError):
        check_segregation_of_duties(admin, creator_id)


@pytest.mark.asyncio
async def test_http_auth_401_403_and_role_matrix():
    test_app = FastAPI()
    register_error_handlers(test_app)
    test_app.include_router(admin_router, prefix="/api/v1")
    test_app.include_router(audit_v2_router, prefix="/api/v1")
    test_app.include_router(reviews_router, prefix="/api/v1")
    test_app.include_router(submissions_router, prefix="/api/v1")

    uw_dep = Depends(require_role(ReviewerRole.UNDERWRITER))

    @test_app.get("/uw-only")
    async def uw_only(reviewer: Reviewer = uw_dep):
        return {"id": str(reviewer.id)}

    async def _override_db():
        yield _mock_db()

    test_app.dependency_overrides[get_db] = _override_db

    # 401 when X-API-Key missing
    async with AsyncClient(transport=ASGITransport(app=test_app), base_url="http://test") as ac:
        r_missing = await ac.get("/api/v1/admin/reviewers")
    assert r_missing.status_code == 401
    assert r_missing.json()["error"]["code"] == "ERR_UNAUTHENTICATED"

    # 403 ERR_INVALID_API_KEY when key invalid
    with patch(
        "app.api.deps.authenticate",
        new_callable=AsyncMock,
        side_effect=InvalidApiKeyError("Invalid API key."),
    ):
        async with AsyncClient(transport=ASGITransport(app=test_app), base_url="http://test") as ac:
            r_invalid = await ac.get(
                "/api/v1/admin/reviewers", headers={"X-API-Key": "ll_bad_key_123456"}
            )
    assert r_invalid.status_code == 403
    assert r_invalid.json()["error"]["code"] == "ERR_INVALID_API_KEY"

    # Role matrix checks
    intake_rev, _ = _make_reviewer(role=ReviewerRole.INTAKE)
    uw_rev, _ = _make_reviewer(role=ReviewerRole.UNDERWRITER)
    admin_rev, _ = _make_reviewer(role=ReviewerRole.ADMIN)

    app_id = uuid.uuid4()
    sub_id = uuid.uuid4()
    run_id = uuid.uuid4()

    # INTAKE cannot access admin or audit verify or underwriter decision
    test_app.dependency_overrides[get_current_reviewer] = lambda: intake_rev
    async with AsyncClient(transport=ASGITransport(app=test_app), base_url="http://test") as ac:
        assert (await ac.get("/api/v1/admin/reviewers")).status_code == 403
        assert (await ac.get("/api/v1/audit/verify")).status_code == 403
        assert (
            await ac.post(
                f"/api/v1/applications/{app_id}/decision",
                json={"decision": "APPROVED", "analysis_run_id": str(run_id)},
            )
        ).status_code == 403

    # UNDERWRITER cannot access admin or submission upload
    test_app.dependency_overrides[get_current_reviewer] = lambda: uw_rev
    async with AsyncClient(transport=ASGITransport(app=test_app), base_url="http://test") as ac:
        assert (await ac.get("/api/v1/admin/reviewers")).status_code == 403
        assert (
            await ac.post(
                f"/api/v1/applications/{app_id}/submissions/{sub_id}/files/presigned-url",
                json={"original_filename": "a.pdf", "content_type": "application/pdf"},
            )
        ).status_code == 403
        assert (await ac.get("/uw-only")).status_code == 200

    # ADMIN cannot record decisions, can manage reviewers
    test_app.dependency_overrides[get_current_reviewer] = lambda: admin_rev
    with patch(
        "app.api.routers.admin.get_reviewers_page",
        new_callable=AsyncMock,
        return_value=([admin_rev], None),
    ):
        async with AsyncClient(transport=ASGITransport(app=test_app), base_url="http://test") as ac:
            assert (
                await ac.post(
                    f"/api/v1/applications/{app_id}/decision",
                    json={"decision": "APPROVED", "analysis_run_id": str(run_id)},
                )
            ).status_code == 403
            r_list = await ac.get("/api/v1/admin/reviewers")
            assert r_list.status_code == 200
            items = r_list.json()["items"]
            assert len(items) == 1
            assert "api_key" not in items[0]
            assert "api_key_hash" not in items[0]


@pytest.mark.asyncio
async def test_admin_router_create_rotate_deactivate():
    test_app = FastAPI()
    register_error_handlers(test_app)
    test_app.include_router(admin_router, prefix="/api/v1")

    admin_rev, _ = _make_reviewer(role=ReviewerRole.ADMIN)
    created_rev, created_key = _make_reviewer(role=ReviewerRole.INTAKE)

    async def _override_db():
        yield _mock_db()

    test_app.dependency_overrides[get_db] = _override_db
    test_app.dependency_overrides[get_current_reviewer] = lambda: admin_rev

    with (
        patch(
            "app.api.routers.admin.create_reviewer",
            new_callable=AsyncMock,
            return_value=(created_rev, created_key),
        ),
        patch(
            "app.api.routers.admin.rotate_key",
            new_callable=AsyncMock,
            return_value=(created_rev, "ll_new_key_not_secret_12345678901234567890"),
        ),
        patch(
            "app.api.routers.admin.deactivate_reviewer",
            new_callable=AsyncMock,
            return_value=created_rev,
        ),
    ):
        async with AsyncClient(transport=ASGITransport(app=test_app), base_url="http://test") as ac:
            r_create = await ac.post(
                "/api/v1/admin/reviewers",
                json={"display_name": "Intake LOS", "role": "INTAKE"},
            )
            r_rot = await ac.post(f"/api/v1/admin/reviewers/{created_rev.id}/rotate-key")
            r_deact = await ac.post(f"/api/v1/admin/reviewers/{created_rev.id}/deactivate")

    assert r_create.status_code == 201
    assert r_create.json()["api_key"] == created_key
    assert r_rot.status_code == 200
    assert r_rot.json()["api_key"].startswith("ll_new_key")
    assert r_deact.status_code == 200


@pytest.mark.asyncio
async def test_issue_dev_operator_session_creates_distinct_roles_and_rotates(fresh_dev_keys):
    db = _mock_db()

    with (
        patch(
            "app.services.reviewer_service.get_reviewer_by_email",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch("app.services.reviewer_service.append_event", new_callable=AsyncMock) as audit_mock,
    ):
        intake_rev, intake_key = await issue_dev_operator_session(db, role=ReviewerRole.INTAKE)
        uw_rev, uw_key = await issue_dev_operator_session(db, role=ReviewerRole.UNDERWRITER)

    assert intake_key.startswith("ll_")
    assert uw_key.startswith("ll_")
    assert intake_key != uw_key
    assert intake_rev.email != uw_rev.email
    assert intake_rev.role == str(ReviewerRole.INTAKE)
    assert uw_rev.role == str(ReviewerRole.UNDERWRITER)
    assert audit_mock.call_args_list[0].kwargs["event_type"] == AuditEventType.REVIEWER_CREATED

    # Existing inactive dev reviewer gets reactivated + key rotated without changing identity.
    existing, old_key = _make_reviewer(role=ReviewerRole.INTAKE, is_active=False)
    old_hash = hash_api_key(old_key)
    with (
        patch(
            "app.services.reviewer_service.get_reviewer_by_email",
            new_callable=AsyncMock,
            return_value=existing,
        ),
        patch("app.services.reviewer_service.append_event", new_callable=AsyncMock) as rot_audit,
    ):
        rotated_rev, new_key = await issue_dev_operator_session(db, role=ReviewerRole.INTAKE)

    assert rotated_rev.id == existing.id
    assert rotated_rev.is_active is True
    assert new_key != old_key
    assert rotated_rev.api_key_hash != old_hash
    assert rot_audit.call_args.kwargs["event_type"] == AuditEventType.API_KEY_ROTATED


@pytest.mark.asyncio
async def test_issue_dev_operator_session_concurrent_first_login_rotates_the_winner(
    fresh_dev_keys,
):
    """Two first logins for one role race on the unique email: the loser rotates the winner's
    key instead of failing with a 500."""
    db = _mock_db()
    winner, _ = _make_reviewer(role=ReviewerRole.UNDERWRITER)

    async def lose_the_race(_db, _reviewer):
        raise IntegrityError("INSERT", {}, Exception("duplicate key value (email)"))

    with (
        patch(
            "app.services.reviewer_service.get_reviewer_by_email",
            new_callable=AsyncMock,
            side_effect=[None, winner],
        ),
        patch("app.services.reviewer_service.insert_reviewer", side_effect=lose_the_race),
        patch("app.services.reviewer_service.append_event", new_callable=AsyncMock) as audit,
    ):
        reviewer, key = await issue_dev_operator_session(db, role=ReviewerRole.UNDERWRITER)

    assert reviewer is winner and reviewer.api_key_hash == hash_api_key(key)
    assert audit.call_args.kwargs["event_type"] == AuditEventType.API_KEY_ROTATED
    db.commit.assert_awaited_once()


@pytest.mark.parametrize(
    ("enabled", "env", "expected"),
    [
        (False, "dev", False),  # default: an unset flag keeps quick-login off even in dev
        (True, "dev", True),
        (True, "prod", False),
        (True, "staging", False),
        (True, "test", False),
    ],
)
def test_dev_login_needs_flag_and_dev_env(enabled, env, expected):
    s = Settings(
        **_BASE_KWARGS,
        ENABLE_DEV_LOGIN=enabled,
        APP_ENV=env,
        LLM_PROVIDER="openai",
        OPENAI_API_KEY="sk-test",
    )
    assert s.dev_login_enabled is expected


def test_dev_login_is_off_by_default():
    assert Settings.model_fields["ENABLE_DEV_LOGIN"].default is False


@pytest.fixture
def fresh_dev_keys(monkeypatch):
    from app.services import reviewer_service

    monkeypatch.setattr(reviewer_service, "_dev_session_keys", {})
    return reviewer_service._dev_session_keys


@pytest.mark.asyncio
async def test_dev_login_second_tab_reuses_the_key_instead_of_rotating(fresh_dev_keys):
    """Two tabs on one role: the second login returns the same, still-valid key (no rotation,
    no write), so the first tab is not logged out."""
    db = _mock_db()
    created: dict[str, Reviewer] = {}

    async def by_email(_db, _email):
        return created.get("r")

    async def insert(_db, reviewer):
        created["r"] = reviewer

    with (
        patch("app.services.reviewer_service.get_reviewer_by_email", side_effect=by_email),
        patch("app.services.reviewer_service.insert_reviewer", side_effect=insert),
        patch("app.services.reviewer_service.append_event", new_callable=AsyncMock) as audit,
    ):
        first, key1 = await issue_dev_operator_session(db, role=ReviewerRole.INTAKE)
        second, key2 = await issue_dev_operator_session(db, role=ReviewerRole.INTAKE)

    assert key1 == key2 and first is second
    assert second.api_key_hash == hash_api_key(key1)
    assert audit.await_count == 1  # only REVIEWER_CREATED; the second tab wrote nothing
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["rotated_elsewhere", "deactivated", "role_changed"])
async def test_dev_login_issues_a_new_key_when_the_cached_one_is_no_longer_valid(
    fresh_dev_keys, change
):
    reviewer, old_key = _make_reviewer(role=ReviewerRole.UNDERWRITER)
    fresh_dev_keys[ReviewerRole.UNDERWRITER] = old_key
    if change == "rotated_elsewhere":
        reviewer.api_key_hash = hash_api_key("ll_someone_rotated_it_via_the_admin_api")
    elif change == "deactivated":
        reviewer.is_active = False
    else:
        reviewer.role = str(ReviewerRole.INTAKE)

    with (
        patch(
            "app.services.reviewer_service.get_reviewer_by_email",
            new_callable=AsyncMock,
            return_value=reviewer,
        ),
        patch("app.services.reviewer_service.append_event", new_callable=AsyncMock) as audit,
    ):
        _, new_key = await issue_dev_operator_session(_mock_db(), role=ReviewerRole.UNDERWRITER)

    assert new_key != old_key and reviewer.api_key_hash == hash_api_key(new_key)
    assert reviewer.is_active and reviewer.role == str(ReviewerRole.UNDERWRITER)
    assert audit.call_args.kwargs["event_type"] == AuditEventType.API_KEY_ROTATED
    assert fresh_dev_keys[ReviewerRole.UNDERWRITER] == new_key


@pytest.mark.asyncio
async def test_dev_login_race_loser_shares_the_winners_key(fresh_dev_keys):
    winner, winner_key = _make_reviewer(role=ReviewerRole.ADMIN)
    fresh_dev_keys[ReviewerRole.ADMIN] = winner_key  # the winning request stored its key
    db = _mock_db()

    async def lose_the_race(_db, _reviewer):
        raise IntegrityError("INSERT", {}, Exception("duplicate key value (email)"))

    with (
        patch(
            "app.services.reviewer_service.get_reviewer_by_email",
            new_callable=AsyncMock,
            side_effect=[None, winner],
        ),
        patch("app.services.reviewer_service.insert_reviewer", side_effect=lose_the_race),
        patch("app.services.reviewer_service.append_event", new_callable=AsyncMock) as audit,
    ):
        reviewer, key = await issue_dev_operator_session(db, role=ReviewerRole.ADMIN)

    assert reviewer is winner and key == winner_key
    assert winner.api_key_hash == hash_api_key(winner_key)  # not rotated
    audit.assert_not_awaited()
    db.commit.assert_not_awaited()
