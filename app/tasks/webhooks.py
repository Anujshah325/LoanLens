"""
app/tasks/webhooks.py
---------------------
Celery task wrapper for delivering signed status webhooks with retries (M13 §4.4).
"""

import logging
from typing import Any

from app.core.config import settings
from app.core.task_names import WEBHOOK_TASK
from app.services.webhooks import deliver_webhook_sync, serialize_webhook_body
from app.worker import celery_app

logger = logging.getLogger(__name__)

# Exponential backoff per M13 §4.4: 30s, 2m, 10m.
WEBHOOK_RETRY_COUNTDOWNS = (30, 120, 600)


@celery_app.task(bind=True, name=WEBHOOK_TASK, max_retries=len(WEBHOOK_RETRY_COUNTDOWNS))
def deliver_status_webhook(self, payload: dict[str, Any]) -> dict[str, Any]:
    """Deliver an APPLICATION_STATUS_CHANGED webhook with HMAC signature and bounded retries."""
    url = settings.WEBHOOK_URL
    if not url:
        return {"delivered": False, "reason": "webhook_url_unset"}

    body_bytes = serialize_webhook_body(payload)
    try:
        status_code = deliver_webhook_sync(
            url=url, secret=settings.WEBHOOK_SECRET, body_bytes=body_bytes
        )
        return {"delivered": True, "status_code": status_code}
    except Exception as exc:
        attempt = self.request.retries
        if attempt < len(WEBHOOK_RETRY_COUNTDOWNS):
            logger.warning(
                "Webhook delivery attempt %d failed for application %s: %s",
                attempt + 1,
                payload.get("application_id"),
                type(exc).__name__,
            )
            raise self.retry(exc=exc, countdown=WEBHOOK_RETRY_COUNTDOWNS[attempt]) from exc
        logger.error(
            "Webhook delivery exhausted retries for application %s (%s)",
            payload.get("application_id"),
            type(exc).__name__,
        )
        return {"delivered": False, "reason": type(exc).__name__}
