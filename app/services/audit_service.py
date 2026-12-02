"""
app/services/audit_service.py
-------------------------------
Service layer for audit ledger operations (M14).

Includes:
  - v2 event-based, globally hash-chained `audit_events` ledger (P0-02):
    canonical JSON, payload hashing, `append_event`, and `verify_events_chain`.
  - Legacy `AuditService` (`strict_audit_ledger`), kept read-only/compatible until P1-14.
"""

import hashlib
import json
import logging
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_audit_ledger
from app.core.errors import NotFoundError, ValidationFailedError
from app.domain.enums import ActorType, AuditEventType
from app.repositories.audit_repo import (
    AuditEvent,
    get_audit_event_by_seq,
    get_audit_events_batch,
    get_audit_events_by_application,
    get_last_seq_for_application,
    insert_audit_event,
)

logger = logging.getLogger(__name__)

# The genesis hash used by the PostgreSQL trigger for the very first entry.
GENESIS_HASH = "0" * 64
_ACTOR_ID_RE = re.compile(r"^[A-Za-z0-9:_-]{1,100}$")
_MAX_PROBLEMS_LISTED = 100
_VERIFY_BATCH_SIZE = 1000


@dataclass(frozen=True, slots=True)
class Actor:
    """Identifies who triggered an audit event (REVIEWER or SYSTEM)."""

    actor_type: ActorType
    actor_id: str

    def __post_init__(self) -> None:
        if not _ACTOR_ID_RE.match(self.actor_id):
            raise ValueError(
                "actor_id must match ^[A-Za-z0-9:_-]{1,100}$ to avoid hash separator ambiguity."
            )

    @classmethod
    def reviewer(cls, reviewer_id: uuid.UUID | str) -> "Actor":
        """Construct an Actor for an authenticated human/API reviewer."""
        return cls(actor_type=ActorType.REVIEWER, actor_id=str(reviewer_id))

    @classmethod
    def system(cls, component: str) -> "Actor":
        """Construct an Actor for an internal system component (e.g. 'ingestion')."""
        return cls(actor_type=ActorType.SYSTEM, actor_id=f"system:{component}")


def to_audit_value(value: Any) -> Any:
    """Convert domain types (Decimal, UUID, date, datetime) into JSON-safe audit primitives."""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        raise ValueError("Floats are not permitted in audit payloads; use Decimal or str.")
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, datetime):
        utc_dt = (
            value.replace(tzinfo=UTC)
            if value.tzinfo is None
            else value.astimezone(UTC)
        )
        return utc_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, (list, tuple)):
        return [to_audit_value(item) for item in value]
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for k, v in value.items():
            if not isinstance(k, str):
                raise ValueError(f"Audit dict keys must be str, got {type(k).__name__}.")
            result[k] = to_audit_value(v)
        return result
    raise ValueError(f"Unsupported type in audit payload: {type(value).__name__}")


def _validate_canonical_obj(obj: Any) -> None:
    """Reject floats, non-str dict keys, and non-primitive types before JSON serialisation."""
    if obj is None or isinstance(obj, (bool, int, str)):
        return
    if isinstance(obj, float):
        raise ValueError("Floats are not permitted in canonical audit JSON.")
    if isinstance(obj, list):
        for item in obj:
            _validate_canonical_obj(item)
        return
    if isinstance(obj, dict):
        for k, v in obj.items():
            if not isinstance(k, str):
                raise ValueError(f"Audit dict keys must be str, got {type(k).__name__}.")
            _validate_canonical_obj(v)
        return
    raise ValueError(
        f"Unsupported type {type(obj).__name__} in canonical JSON; convert via to_audit_value()."
    )


def canonical_json(obj: Any) -> str:
    """Serialise an audit payload into deterministic canonical JSON (no floats)."""
    _validate_canonical_obj(obj)
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def compute_payload_hash(payload: dict[str, Any]) -> str:
    """Compute SHA-256 hex digest of a canonicalised payload dict."""
    if not isinstance(payload, dict):
        raise ValueError("Audit payload must be a dict.")
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def expected_self_hash(event: Any) -> str:
    """Recompute the exact SHA-256 self_hash produced by the Postgres insert trigger."""
    occurred_utc = (
        event.occurred_at.replace(tzinfo=UTC)
        if event.occurred_at.tzinfo is None
        else event.occurred_at.astimezone(UTC)
    )
    occurred_str = occurred_utc.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    parts = [
        str(event.seq),
        str(event.event_id),
        str(event.event_type),
        str(event.application_id or ""),
        str(event.analysis_run_id or ""),
        str(event.actor_type),
        str(event.actor_id),
        occurred_str,
        str(event.payload_hash),
        str(event.prev_hash),
    ]
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


async def append_event(
    db: AsyncSession,
    *,
    event_type: AuditEventType | str,
    actor: Actor,
    payload: dict[str, Any],
    application_id: uuid.UUID | None = None,
    analysis_run_id: uuid.UUID | None = None,
) -> AuditEvent:
    """
    Append an audit event to the caller's database session (flushed, not committed).
    Commits atomically alongside the caller's business transaction.
    """
    payload_hash = compute_payload_hash(payload)
    now_utc = datetime.now(UTC)
    event = AuditEvent(
        event_id=uuid.uuid4(),
        event_type=str(event_type),
        application_id=application_id,
        analysis_run_id=analysis_run_id,
        actor_type=str(actor.actor_type),
        actor_id=actor.actor_id,
        payload=payload,
        payload_hash=payload_hash,
        occurred_at=now_utc,
    )
    return await insert_audit_event(db, event)


def _format_audit_event(event: AuditEvent) -> dict[str, Any]:
    return {
        "seq": event.seq,
        "event_id": str(event.event_id),
        "event_type": event.event_type,
        "application_id": str(event.application_id) if event.application_id else None,
        "analysis_run_id": str(event.analysis_run_id) if event.analysis_run_id else None,
        "actor_type": event.actor_type,
        "actor_id": event.actor_id,
        "payload": event.payload,
        "payload_hash": event.payload_hash,
        "prev_hash": event.prev_hash,
        "self_hash": event.self_hash,
        "occurred_at": (
            event.occurred_at.astimezone(UTC).isoformat()
            if event.occurred_at
            else None
        ),
    }


async def verify_events_chain(
    db: AsyncSession,
    from_seq: int = 1,
    to_seq: int | None = None,
) -> dict[str, Any]:
    """
    Verify the global `audit_events` hash chain in `seq` order (batches of 1,000).
    Checks SEQ_GAP, PREV_LINK_MISMATCH, PAYLOAD_HASH_MISMATCH, and HASH_MISMATCH.
    """
    if from_seq < 1:
        raise ValidationFailedError("from_seq must be >= 1.", details={"from_seq": from_seq})
    if to_seq is not None and to_seq < from_seq:
        raise ValidationFailedError(
            "to_seq must be >= from_seq.",
            details={"from_seq": from_seq, "to_seq": to_seq},
        )

    problems: list[dict[str, Any]] = []

    def _add_problem(seq: int, problem: str) -> None:
        if len(problems) < _MAX_PROBLEMS_LISTED:
            problems.append({"seq": seq, "problem": problem})

    expected_prev_hash: str | None
    if from_seq == 1:
        expected_prev_hash = GENESIS_HASH
    else:
        prev_row = await get_audit_event_by_seq(db, from_seq - 1)
        if prev_row is None:
            _add_problem(from_seq - 1, "SEQ_GAP")
            expected_prev_hash = None
        else:
            expected_prev_hash = prev_row.self_hash

    events_checked = 0
    expected_seq = from_seq
    after_seq = from_seq - 1

    while True:
        batch = await get_audit_events_batch(
            db, after_seq=after_seq, to_seq=to_seq, limit=_VERIFY_BATCH_SIZE
        )
        if not batch:
            break

        for row in batch:
            events_checked += 1

            if row.seq != expected_seq:
                _add_problem(expected_seq, "SEQ_GAP")

            if expected_prev_hash is not None and row.prev_hash != expected_prev_hash:
                _add_problem(row.seq, "PREV_LINK_MISMATCH")

            try:
                computed_payload_hash = compute_payload_hash(row.payload)
                if row.payload_hash != computed_payload_hash:
                    _add_problem(row.seq, "PAYLOAD_HASH_MISMATCH")
            except ValueError:
                _add_problem(row.seq, "PAYLOAD_HASH_MISMATCH")

            if row.self_hash != expected_self_hash(row):
                _add_problem(row.seq, "HASH_MISMATCH")

            expected_seq = row.seq + 1
            expected_prev_hash = row.self_hash
            after_seq = row.seq

        if len(batch) < _VERIFY_BATCH_SIZE:
            break

    return {
        "chain_intact": len(problems) == 0,
        "events_checked": events_checked,
        "first_broken_seq": problems[0]["seq"] if problems else None,
        "problems": problems,
    }


async def get_application_audit(
    db: AsyncSession, application_id: uuid.UUID
) -> dict[str, Any]:
    """Return all audit events for an application ordered by seq."""
    events = await get_audit_events_by_application(db, application_id)
    return {
        "application_id": str(application_id),
        "events": [_format_audit_event(e) for e in events],
    }


async def verify_application_audit(
    db: AsyncSession, application_id: uuid.UUID
) -> dict[str, Any]:
    """Verify the global chain up to the application's last event and return its events."""
    last_seq = await get_last_seq_for_application(db, application_id)
    if last_seq is None:
        raise NotFoundError(
            f"No audit events found for application '{application_id}'.",
            details={"application_id": str(application_id)},
        )
    verification = await verify_events_chain(db, from_seq=1, to_seq=last_seq)
    events = await get_audit_events_by_application(db, application_id)
    return {
        "application_id": str(application_id),
        **verification,
        "events": [_format_audit_event(e) for e in events],
    }


# ---------------------------------------------------------------------------
# Legacy v1 AuditService (strict_audit_ledger) — retained until P1-14
# ---------------------------------------------------------------------------


class AuditService:
    """Stateless service for the legacy `strict_audit_ledger` table."""

    @staticmethod
    async def get_ledger(*, borrower_id: str, db: AsyncSession) -> dict:
        """Fetch legacy audit ledger entries for a borrower."""
        records = await get_audit_ledger(db, borrower_id)
        return {
            "borrower_id": borrower_id,
            "ledger_entries": [
                {
                    "seq": r.seq,
                    "workflow_thread_id": r.workflow_thread_id,
                    "action_type": r.action_type,
                    "human_decision": r.human_decision,
                    "proposed_diff": r.proposed_diff,
                    "ai_reasoning": r.ai_reasoning,
                    "human_reviewer_id": r.human_reviewer_id,
                    "prev_hash": r.prev_hash,
                    "self_hash": r.self_hash,
                    "executed_at": r.executed_at,
                }
                for r in records
            ],
        }

    @staticmethod
    async def verify_chain(*, borrower_id: str, db: AsyncSession) -> dict:
        """Legacy per-borrower chain check (retained until P1-14)."""
        records = await get_audit_ledger(db, borrower_id)
        if not records:
            raise LookupError(f"No audit records found for borrower '{borrower_id}'.")

        results = []
        chain_intact = True

        for i, r in enumerate(records):
            prev_hash = records[i - 1].self_hash if i > 0 else GENESIS_HASH
            reviewer = r.human_reviewer_id or ""

            raw = (
                (r.workflow_thread_id or "")
                + (r.action_type or "")
                + reviewer
                + (r.human_decision or "")
                + prev_hash
            )
            expected_hash = hashlib.sha256(raw.encode()).hexdigest()

            hash_ok = r.self_hash == expected_hash
            chain_ok = r.prev_hash == prev_hash

            if not hash_ok or not chain_ok:
                chain_intact = False

            results.append(
                {
                    "seq": r.seq,
                    "hash_ok": hash_ok,
                    "chain_ok": chain_ok,
                    "stored_hash": r.self_hash,
                    "expected_hash": expected_hash,
                    "stored_prev_hash": r.prev_hash,
                    "expected_prev_hash": prev_hash,
                }
            )

        return {
            "borrower_id": borrower_id,
            "records_checked": len(results),
            "chain_intact": chain_intact,
            "verification": results,
        }


# Module-level singleton.
audit_service = AuditService()
