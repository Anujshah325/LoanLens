"""
app/tasks/ingestion.py
----------------------
Celery entry point for submission ingestion (M04 §4.2). All logic lives in
`app.services.ingestion_service`; this module only handles retries.
"""

import logging
import uuid

from app.core.task_names import INGESTION_TASK
from app.services.ingestion_service import failure_code_for, ingest_submission, mark_failed
from app.worker import celery_app, run_async

logger = logging.getLogger(__name__)

# Backoff for unexpected errors: 30 s, 2 min, 5 min; then the submission fails (M04 §4.2).
RETRY_COUNTDOWNS = (30, 120, 300)


@celery_app.task(bind=True, name=INGESTION_TASK, max_retries=len(RETRY_COUNTDOWNS))
def process_submission(self, submission_id: str) -> str:
    """Ingest one submission; safe to run more than once for the same id."""
    sub_id = uuid.UUID(submission_id)
    try:
        return run_async(ingest_submission(sub_id))
    except Exception as exc:
        attempt = self.request.retries
        if attempt < len(RETRY_COUNTDOWNS):
            logger.warning(
                "Ingestion of %s failed (attempt %d); retrying in %ds: %s",
                submission_id,
                attempt + 1,
                RETRY_COUNTDOWNS[attempt],
                type(exc).__name__,
                extra={"submission_id": submission_id},
            )
            raise self.retry(exc=exc, countdown=RETRY_COUNTDOWNS[attempt]) from exc
        code = failure_code_for(exc)
        logger.exception(
            "Ingestion of %s failed after %d retries; marking %s",
            submission_id,
            attempt,
            code,
            extra={"submission_id": submission_id},
        )
        run_async(mark_failed(sub_id, code, f"Ingestion failed: {type(exc).__name__}"))
        return f"failed:{code}"
