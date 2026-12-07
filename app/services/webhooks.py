"""
app/services/webhooks.py
------------------------
Optional HMAC-SHA256 signed webhook builder and Celery dispatcher (M13 §4.4, API_SPEC §2.9).
Never blocks or fails workflow transitions when webhook endpoints are unreachable.
"""

import hashlib
import hmac
import json
import logging
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx

from app.core.config import settings
from app.core.task_names import WEBHOOK_TASK

logger = logging.getLogger(__name__)

WEBHOOK_TIMEOUT_SECONDS = 10.0


def build_status_webhook_payload(
    *,
    application_id: uuid.UUID | str,
    external_ref: str | None,
    status: str,
    risk_tier: int | None = None,
    occurred_at: datetime | None = None,
) -> dict[str, Any]:
    """Construct canonical APPLICATION_STATUS_CHANGED payload matching API_SPEC §2.9."""
    ts = (occurred_at or datetime.now(UTC)).isoformat()
    return {
        "event": "APPLICATION_STATUS_CHANGED",
        "application_id": str(application_id),
        "external_ref": external_ref,
        "status": status,
        "risk_tier": risk_tier,
        "occurred_at": ts,
    }


def serialize_webhook_body(payload: dict[str, Any]) -> bytes:
    """Serialize payload canonically so sender and verifier compute identical HMAC digests."""
    return json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")


def sign_webhook_body(body_bytes: bytes, secret: str) -> str:
    """Compute HMAC-SHA256 signature header value (`sha256=<hex>`)."""
    digest = hmac.new(secret.encode("utf-8"), body_bytes, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def deliver_webhook_sync(
    *,
    url: str,
    secret: str | None,
    body_bytes: bytes,
    timeout: float = WEBHOOK_TIMEOUT_SECONDS,
) -> int:
    """POST a webhook payload synchronously with optional HMAC signature; raises on HTTP >=400."""
    headers = {"Content-Type": "application/json"}
    if secret:
        headers["X-LoanLens-Signature"] = sign_webhook_body(body_bytes, secret)
    with httpx.Client(timeout=timeout) as client:
        response = client.post(url, content=body_bytes, headers=headers)
        response.raise_for_status()
        return response.status_code


def enqueue_status_webhook(
    *,
    application_id: uuid.UUID | str,
    external_ref: str | None,
    status: str,
    risk_tier: int | None = None,
) -> None:
    """Enqueue async status webhook via Celery if WEBHOOK_URL is configured (fire-and-forget)."""
    if not settings.WEBHOOK_URL:
        return
    try:
        from app.worker import celery_app

        payload = build_status_webhook_payload(
            application_id=application_id,
            external_ref=external_ref,
            status=status,
            risk_tier=risk_tier,
        )
        celery_app.send_task(WEBHOOK_TASK, args=[payload])
    except Exception:
        logger.warning(
            "Failed to enqueue webhook for application %s status %s",
            application_id,
            status,
            extra={"application_id": str(application_id)},
        )
