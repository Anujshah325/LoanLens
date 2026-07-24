"""
app/services/audit_service.py
-------------------------------
Service layer for audit chain operations.

Encapsulates:
  - Fetching and formatting the complete audit ledger for a borrower
  - Re-deriving the SHA-256 hash chain to verify tamper-evidence

The router should never contain cryptographic logic or ledger formatting.
It calls methods on `audit_service` and returns the result.
"""
import hashlib
import logging

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_audit_ledger

logger = logging.getLogger(__name__)

# The genesis hash used by the PostgreSQL trigger for the very first entry.
GENESIS_HASH = "0" * 64


class AuditService:
    """
    Stateless service — the database session is passed per-call.
    """

    # ------------------------------------------------------------------
    # LEDGER RETRIEVAL
    # ------------------------------------------------------------------
    @staticmethod
    async def get_ledger(*, borrower_id: str, db: AsyncSession) -> dict:
        """
        Fetches the complete, tamper-evident history of decisions for a borrower.

        Returns:
            dict with borrower_id and a list of formatted ledger entries.
        """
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

    # ------------------------------------------------------------------
    # CHAIN VERIFICATION
    # ------------------------------------------------------------------
    @staticmethod
    async def verify_chain(*, borrower_id: str, db: AsyncSession) -> dict:
        """
        Re-derives and verifies the cryptographic hash chain for a borrower's
        entire audit ledger — proving no entry has been tampered with or deleted.

        The self_hash stored by the PostgreSQL trigger is recomputed in Python
        using the identical formula:
            SHA-256(workflow_thread_id + action_type + human_reviewer_id + human_decision + prev_hash)

        Returns:
            dict with borrower_id, records_checked, chain_intact (bool),
            and a per-record verification list.

        Raises:
            LookupError: If no audit records exist for the borrower.
        """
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

            results.append({
                "seq": r.seq,
                "hash_ok": hash_ok,
                "chain_ok": chain_ok,
                "stored_hash": r.self_hash,
                "expected_hash": expected_hash,
                "stored_prev_hash": r.prev_hash,
                "expected_prev_hash": prev_hash,
            })

        return {
            "borrower_id": borrower_id,
            "records_checked": len(results),
            "chain_intact": chain_intact,
            "verification": results,
        }


# Module-level singleton.
audit_service = AuditService()
