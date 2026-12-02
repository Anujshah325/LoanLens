"""Unit tests for v2 audit ledger (`audit_events`, canonical JSON, hashing, verifier) (M14)."""

import hashlib
import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.api.deps import get_current_reviewer
from app.api.errors import register_error_handlers
from app.api.routers.audit import router as audit_v2_router
from app.core.database import get_db
from app.core.errors import ValidationFailedError
from app.domain.enums import ActorType, AuditEventType
from app.repositories.reviewers_repo import Reviewer
from app.services.audit_service import (
    GENESIS_HASH,
    Actor,
    append_event,
    canonical_json,
    compute_payload_hash,
    expected_self_hash,
    get_application_audit,
    to_audit_value,
    verify_application_audit,
    verify_events_chain,
)


def _make_event_row(
    *,
    seq: int,
    prev_hash: str,
    event_type: str = "DECISION_RECORDED",
    payload: dict | None = None,
    application_id: uuid.UUID | None = None,
    analysis_run_id: uuid.UUID | None = None,
    actor_type: str = "REVIEWER",
    actor_id: str = "rev-1",
    occurred_at: datetime | None = None,
) -> SimpleNamespace:
    event_id = uuid.uuid4()
    payload = payload if payload is not None else {"decision": "APPROVED", "tier": 3}
    payload_hash = compute_payload_hash(payload)
    occ = occurred_at or datetime(2026, 12, 1, 12, 0, seq, tzinfo=UTC)
    row = SimpleNamespace(
        seq=seq,
        event_id=event_id,
        event_type=event_type,
        application_id=application_id,
        analysis_run_id=analysis_run_id,
        actor_type=actor_type,
        actor_id=actor_id,
        payload=payload,
        payload_hash=payload_hash,
        prev_hash=prev_hash,
        self_hash="",
        occurred_at=occ,
    )
    row.self_hash = expected_self_hash(row)
    return row


def test_canonical_json_key_order_unicode_and_nested():
    obj = {"b": 1, "a": {"z": "₹500", "a": [True, None, "ok"]}}
    assert canonical_json(obj) == '{"a":{"a":[true,null,"ok"],"z":"₹500"},"b":1}'


def test_canonical_json_rejects_floats():
    with pytest.raises(ValueError, match="Floats"):
        canonical_json({"amount": 12.34})
    with pytest.raises(ValueError, match="Floats"):
        canonical_json({"nested": [{"x": 0.1}]})


def test_to_audit_value_converts_domain_types_and_rejects_float():
    uid = uuid.UUID("11111111-1111-1111-1111-111111111111")
    dt = datetime(2026, 12, 1, 10, 30, 0, 123456, tzinfo=UTC)
    converted = to_audit_value(
        {
            "amount": Decimal("1250.50"),
            "id": uid,
            "date": date(2026, 12, 1),
            "ts": dt,
            "items": [Decimal("1.00"), None, False],
        }
    )
    assert converted == {
        "amount": "1250.50",
        "id": "11111111-1111-1111-1111-111111111111",
        "date": "2026-12-01",
        "ts": "2026-12-01T10:30:00.123456Z",
        "items": ["1.00", None, False],
    }
    assert canonical_json(converted)
    with pytest.raises(ValueError, match="Floats"):
        to_audit_value({"bad": 1.5})


def test_actor_validation_rejects_pipe_separator():
    assert Actor.reviewer("rev-1").actor_type == ActorType.REVIEWER
    assert Actor.system("ingestion").actor_id == "system:ingestion"
    with pytest.raises(ValueError, match="actor_id"):
        Actor.reviewer("bad|actor")


def test_expected_self_hash_matches_known_vector():
    event_id = uuid.UUID("22222222-2222-2222-2222-222222222222")
    app_id = uuid.UUID("33333333-3333-3333-3333-333333333333")
    row = SimpleNamespace(
        seq=1,
        event_id=event_id,
        event_type="APPLICATION_CREATED",
        application_id=app_id,
        analysis_run_id=None,
        actor_type="REVIEWER",
        actor_id="rev-42",
        occurred_at=datetime(2026, 12, 1, 8, 15, 30, 500, tzinfo=UTC),
        payload_hash="a" * 64,
        prev_hash=GENESIS_HASH,
    )
    raw = (
        f"1|{event_id}|APPLICATION_CREATED|{app_id}||REVIEWER|rev-42|"
        f"2026-12-01T08:15:30.000500Z|{'a' * 64}|{GENESIS_HASH}"
    )
    assert expected_self_hash(row) == hashlib.sha256(raw.encode("utf-8")).hexdigest()


@pytest.mark.asyncio
async def test_append_event_flushes_without_commit():
    mock_db = AsyncMock()
    mock_db.add = MagicMock()
    payload = {"application_id": "app-1", "declared_amount": "500000.00"}

    event = await append_event(
        mock_db,
        event_type=AuditEventType.APPLICATION_CREATED,
        actor=Actor.system("api"),
        payload=payload,
    )

    assert event.event_type == "APPLICATION_CREATED"
    assert event.actor_type == "SYSTEM"
    assert event.actor_id == "system:api"
    assert event.payload_hash == compute_payload_hash(payload)
    mock_db.add.assert_called_once_with(event)
    mock_db.flush.assert_awaited_once()
    mock_db.commit.assert_not_called()


@pytest.mark.asyncio
async def test_verify_events_chain_intact():
    row1 = _make_event_row(seq=1, prev_hash=GENESIS_HASH)
    row2 = _make_event_row(
        seq=2, prev_hash=row1.self_hash, actor_type="SYSTEM", actor_id="system:api"
    )

    mock_db = AsyncMock()
    with patch(
        "app.services.audit_service.get_audit_events_batch",
        new_callable=AsyncMock,
        side_effect=[[row1, row2], []],
    ):
        res = await verify_events_chain(mock_db)

    assert res == {
        "chain_intact": True,
        "events_checked": 2,
        "first_broken_seq": None,
        "problems": [],
    }


@pytest.mark.asyncio
async def test_verify_events_chain_detects_seq_gap_payload_and_hash_tamper():
    row1 = _make_event_row(seq=1, prev_hash=GENESIS_HASH)
    row3 = _make_event_row(seq=3, prev_hash=row1.self_hash)
    row3.payload = {"decision": "TAMPERED"}  # triggers PAYLOAD_HASH_MISMATCH
    row4 = _make_event_row(seq=4, prev_hash="f" * 64)  # triggers PREV_LINK_MISMATCH

    mock_db = AsyncMock()
    with patch(
        "app.services.audit_service.get_audit_events_batch",
        new_callable=AsyncMock,
        side_effect=[[row1, row3, row4], []],
    ):
        res = await verify_events_chain(mock_db)

    assert res["chain_intact"] is False
    assert res["events_checked"] == 3
    assert res["first_broken_seq"] == 2
    assert {"seq": 2, "problem": "SEQ_GAP"} in res["problems"]
    assert {"seq": 3, "problem": "PAYLOAD_HASH_MISMATCH"} in res["problems"]
    assert {"seq": 4, "problem": "PREV_LINK_MISMATCH"} in res["problems"]


@pytest.mark.asyncio
async def test_verify_events_chain_from_seq_gt_1_uses_previous_row():
    row1 = _make_event_row(seq=1, prev_hash=GENESIS_HASH)
    row2 = _make_event_row(seq=2, prev_hash=row1.self_hash)

    mock_db = AsyncMock()
    with (
        patch(
            "app.services.audit_service.get_audit_event_by_seq",
            new_callable=AsyncMock,
            return_value=row1,
        ),
        patch(
            "app.services.audit_service.get_audit_events_batch",
            new_callable=AsyncMock,
            side_effect=[[row2]],
        ),
    ):
        res = await verify_events_chain(mock_db, from_seq=2, to_seq=2)

    assert res["chain_intact"] is True
    assert res["events_checked"] == 1


@pytest.mark.asyncio
async def test_verify_events_chain_validates_bounds():
    mock_db = AsyncMock()
    with pytest.raises(ValidationFailedError):
        await verify_events_chain(mock_db, from_seq=0)
    with pytest.raises(ValidationFailedError):
        await verify_events_chain(mock_db, from_seq=5, to_seq=3)


@pytest.mark.asyncio
async def test_audit_v2_router_endpoints():
    app_id = uuid.uuid4()
    row = _make_event_row(seq=1, prev_hash=GENESIS_HASH, application_id=app_id)

    test_app = FastAPI()
    register_error_handlers(test_app)
    test_app.include_router(audit_v2_router, prefix="/api/v1")

    async def _override_db():
        yield AsyncMock()

    test_app.dependency_overrides[get_db] = _override_db
    test_app.dependency_overrides[get_current_reviewer] = lambda: Reviewer(
        id=uuid.uuid4(),
        display_name="admin",
        email=None,
        role="ADMIN",
        api_key_prefix="ll_testprefi",
        api_key_hash="0" * 64,
        is_active=True,
        created_at=datetime.now(UTC),
    )

    with (
        patch(
            "app.services.audit_service.get_audit_events_batch",
            new_callable=AsyncMock,
            side_effect=[[row]],
        ),
        patch(
            "app.services.audit_service.get_audit_events_by_application",
            new_callable=AsyncMock,
            return_value=[row],
        ),
        patch(
            "app.services.audit_service.get_last_seq_for_application",
            new_callable=AsyncMock,
            return_value=1,
        ),
    ):
        async with AsyncClient(
            transport=ASGITransport(app=test_app), base_url="http://test"
        ) as ac:
            r_verify = await ac.get("/api/v1/audit/verify")
            r_app = await ac.get(f"/api/v1/applications/{app_id}/audit")

    assert r_verify.status_code == 200
    assert r_verify.json()["chain_intact"] is True
    assert r_app.status_code == 200
    assert len(r_app.json()["events"]) == 1

    # Also exercise get_application_audit & verify_application_audit directly
    with (
        patch(
            "app.services.audit_service.get_last_seq_for_application",
            new_callable=AsyncMock,
            return_value=1,
        ),
        patch(
            "app.services.audit_service.get_audit_events_batch",
            new_callable=AsyncMock,
            side_effect=[[row]],
        ),
        patch(
            "app.services.audit_service.get_audit_events_by_application",
            new_callable=AsyncMock,
            return_value=[row],
        ),
    ):
        res_app = await get_application_audit(AsyncMock(), app_id)
        res_ver = await verify_application_audit(AsyncMock(), app_id)
    assert res_app["application_id"] == str(app_id)
    assert res_ver["chain_intact"] is True
