"""
app/services/workflow_service.py
---------------------------------
Service layer for LangGraph workflow orchestration.

Encapsulates:
  - Starting a workflow (evidence lookup → graph stream → webhook dispatch)
  - Retrieving the pending proposal from a paused workflow
  - Resuming a workflow after human review (graph resume → audit log write)

The router should never interact with the LangGraph graph directly.
It calls methods on `workflow_orchestration_service` and returns the result.
"""
import asyncio
import hashlib
import json
import logging
import uuid

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.types import Command
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import (
    AsyncSessionLocal,
    append_audit_log,
    get_document_evidence,
)
from app.domain.enums import AuditEventType
from app.services.audit_service import Actor, append_event, to_audit_value
from app.services.workflow import get_compiled_graph

logger = logging.getLogger(__name__)


class WorkflowOrchestrationService:
    """
    Stateless service — all dependencies (checkpointer, db session) are
    passed as method arguments so the class never holds mutable state.
    """

    # ------------------------------------------------------------------
    # ENQUEUE WORKFLOW (Background Celery dispatch)
    # ------------------------------------------------------------------
    @staticmethod
    async def enqueue_start(
        *,
        borrower_id: str,
        callback_url: str | None,
        db: AsyncSession,
    ) -> dict:
        """
        Verify COMPLETED evidence exists for `borrower_id`, enqueue the
        background Celery workflow task, and return immediately with 202 metadata.
        """
        doc_record = await get_document_evidence(db, borrower_id)
        if not doc_record:
            raise LookupError(
                f"No completed document evidence found for borrower '{borrower_id}'."
            )

        thread_id = str(uuid.uuid4())
        from app.worker import run_workflow_task

        run_workflow_task.delay(
            thread_id=thread_id,
            borrower_id=borrower_id,
            callback_url=callback_url,
        )
        return {
            "status": "accepted",
            "thread_id": thread_id,
            "message": "Workflow enqueued for background execution.",
        }

    # ------------------------------------------------------------------
    # START WORKFLOW (Worker execution)
    # ------------------------------------------------------------------
    @staticmethod
    async def start(
        *,
        borrower_id: str,
        callback_url: str | None,
        checkpointer: AsyncPostgresSaver,
        thread_id: str | None = None,
    ) -> dict:
        """
        Fetches evidence, streams the LangGraph execution, and optionally
        dispatches a webhook on completion.

        Args:
            borrower_id: The borrower whose evidence should be evaluated.
            callback_url: Optional webhook URL to POST the result to.
            checkpointer: The LangGraph PostgreSQL checkpointer.
            thread_id: Optional pre-allocated LangGraph thread ID.

        Returns:
            dict with status ("completed" | "interrupted"), thread_id, and
            either final_state or a pause message.

        Raises:
            LookupError: If no completed document evidence exists for the borrower.
        """
        # Open and close the DB connection quickly so it doesn't sit idle
        # during the long LLM execution (preventing idle timeouts from Neon).
        async with AsyncSessionLocal() as db:
            doc_record = await get_document_evidence(db, borrower_id)
            if not doc_record:
                raise LookupError(f"Document evidence not found for borrower '{borrower_id}'.")
            extracted_evidence = doc_record.structured_data

        graph = get_compiled_graph(checkpointer=checkpointer)
        resolved_thread_id = thread_id or str(uuid.uuid4())
        config = {"configurable": {"thread_id": resolved_thread_id}}

        state_generator = graph.astream(
            {
                "evidence": extracted_evidence,
                "borrower_id": borrower_id,
            },
            config,
            stream_mode="values",
        )

        final_state = None
        async for state in state_generator:
            final_state = state

        state_snapshot = await graph.aget_state(config)
        if state_snapshot.next:
            result = {
                "status": "interrupted",
                "thread_id": resolved_thread_id,
                "message": "Workflow paused for human review.",
            }
        else:
            result = {
                "status": "completed",
                "thread_id": resolved_thread_id,
                "final_state": final_state,
            }

        if callback_url:
            await _fire_webhook(str(callback_url), result)

        return result

    # ------------------------------------------------------------------
    # GET PENDING PROPOSAL
    # ------------------------------------------------------------------
    @staticmethod
    async def get_pending_proposal(
        *,
        thread_id: str,
        checkpointer: AsyncPostgresSaver,
    ) -> dict:
        """
        Retrieves the exact state of a paused AI workflow.

        Raises:
            LookupError: If the thread_id doesn't match any known workflow.
        """
        graph = get_compiled_graph(checkpointer=checkpointer)
        config = {"configurable": {"thread_id": thread_id}}

        try:
            state_snapshot = await graph.aget_state(config)
        except Exception as exc:
            logger.exception("Error fetching state for thread %s: %s", thread_id, exc)
            raise LookupError(f"Workflow thread '{thread_id}' not found.") from exc

        if not state_snapshot.next:
            if not state_snapshot.values:
                return {"status": "pending", "thread_id": thread_id}
            return {"status": "completed", "state": state_snapshot.values}

        return {
            "status": "pending_review",
            "identified_anomalies": state_snapshot.values.get("identified_anomalies"),
            "proposed_diff": state_snapshot.values.get("proposed_diff"),
            "risk_tier": state_snapshot.values.get("risk_tier"),
            "tasks": [t.interrupts for t in state_snapshot.tasks if t.interrupts],
        }

    # ------------------------------------------------------------------
    # RESUME WORKFLOW
    # ------------------------------------------------------------------
    @staticmethod
    async def resume(
        *,
        thread_id: str,
        decision: str,
        comments: str | None,
        reviewer_id: str,
        checkpointer: AsyncPostgresSaver,
        db: AsyncSession,
    ) -> dict:
        """
        Resumes a paused workflow with the human underwriter's decision
        and writes the audit log entry.

        Raises:
            RuntimeError: If the graph fails to resume.
        """
        graph = get_compiled_graph(checkpointer=checkpointer)
        config = {"configurable": {"thread_id": thread_id}}

        is_approved = (decision == "APPROVED")
        resume_command = Command(resume={"approved": is_approved, "comments": comments})

        try:
            state_generator = graph.astream(resume_command, config, stream_mode="values")
            final_state = None
            async for state in state_generator:
                final_state = state
        except Exception as exc:
            logger.error("Graph resumption error for thread %s: %s", thread_id, exc)
            raise RuntimeError("Internal server error resuming workflow.") from exc

        # Assemble audit data from the final graph state.
        proposed_diff = final_state.get("proposed_diff") or {} if final_state else {}
        risk_tier = final_state.get("risk_tier") or 1 if final_state else 1
        borrower_id = final_state.get("borrower_id") or "unknown" if final_state else "unknown"
        anomalies: dict = final_state.get("identified_anomalies") or {} if final_state else {}
        evidence: dict = final_state.get("evidence") or {} if final_state else {}
        file_checksum = evidence.get("file_checksum", "N/A")
        document_id_str = evidence.get("document_id")
        
        document_id = None
        if document_id_str:
            try:
                document_id = uuid.UUID(document_id_str)
            except ValueError:
                pass

        audit_data = {
            "workflow_thread_id": thread_id,
            "borrower_id": borrower_id,
            "document_id": document_id,
            "action_type": "PROPOSAL_REVIEW",
            "risk_tier": risk_tier,
            "proposed_diff": proposed_diff,
            "ai_reasoning": json.dumps(anomalies) if anomalies else "No anomalies detected",
            "human_reviewer_id": reviewer_id,
            "human_decision": decision,
            "file_checksum": file_checksum,
        }

        comments_hash = (
            hashlib.sha256(comments.encode("utf-8")).hexdigest() if comments else None
        )
        await append_event(
            db,
            event_type=AuditEventType.DECISION_RECORDED,
            actor=Actor.reviewer(reviewer_id),
            payload=to_audit_value(
                {
                    "thread_id": thread_id,
                    "borrower_id": borrower_id,
                    "document_id": document_id,
                    "decision": decision,
                    "risk_tier": risk_tier,
                    "reviewer_id": reviewer_id,
                    "comments_hash": comments_hash,
                    "file_checksum": file_checksum,
                }
            ),
        )
        await append_audit_log(db, audit_data)

        return {
            "status": "done",
            "result": "Transaction Committed",
            "audit_action": decision,
        }


# ---------------------------------------------------------------------------
# Webhook helper (module-level so it can be easily mocked in tests)
# ---------------------------------------------------------------------------

async def _fire_webhook(url: str, payload: dict) -> None:
    """Fire-and-forget webhook delivery. Failures are logged but never raised."""
    import httpx

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(url, json=payload)
            logger.info("[ webhook ] Delivered to %s — HTTP %d", url, resp.status_code)
    except Exception as exc:
        logger.warning("[ webhook ] Failed to deliver to %s: %s", url, exc)


# Module-level singleton.
workflow_orchestration_service = WorkflowOrchestrationService()
