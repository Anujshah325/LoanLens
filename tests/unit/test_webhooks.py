"""Unit tests for HMAC-SHA256 webhooks & Celery delivery retries (M13 §4.4, P1-12)."""

import hashlib
import hmac
import json
import uuid
from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import pytest

from app.core.task_names import WEBHOOK_TASK
from app.services import webhooks as webhooks_service
from app.services.webhooks import (
    build_status_webhook_payload,
    deliver_webhook_sync,
    enqueue_status_webhook,
    serialize_webhook_body,
    sign_webhook_body,
)
from app.tasks.webhooks import WEBHOOK_RETRY_COUNTDOWNS, deliver_status_webhook


def test_webhook_payload_serialization_and_hmac_signature():
    app_id = uuid.UUID("11111111-2222-3333-4444-555555555555")
    ts = datetime(2026, 12, 4, 12, 0, 0, tzinfo=UTC)
    payload = build_status_webhook_payload(
        application_id=app_id,
        external_ref="EXT-9001",
        status="IN_REVIEW",
        risk_tier=3,
        occurred_at=ts,
    )
    assert payload == {
        "event": "APPLICATION_STATUS_CHANGED",
        "application_id": str(app_id),
        "external_ref": "EXT-9001",
        "status": "IN_REVIEW",
        "risk_tier": 3,
        "occurred_at": "2026-12-04T12:00:00+00:00",
    }

    body = serialize_webhook_body(payload)
    assert json.loads(body.decode("utf-8")) == payload

    sig = sign_webhook_body(body, "super-secret")
    expected = hmac.new(b"super-secret", body, hashlib.sha256).hexdigest()
    assert sig == f"sha256={expected}"


def test_deliver_webhook_sync_sends_signature_only_when_secret_present():
    resp_ok = MagicMock(status_code=200)
    resp_ok.raise_for_status = MagicMock()
    client_inst = MagicMock()
    client_inst.post.return_value = resp_ok
    client_cm = MagicMock()
    client_cm.__enter__.return_value = client_inst
    client_cm.__exit__.return_value = None

    body = b'{"event":"APPLICATION_STATUS_CHANGED"}'
    with patch("app.services.webhooks.httpx.Client", return_value=client_cm):
        status = deliver_webhook_sync(
            url="https://hooks.example.com/status",
            secret="webhook-secret",
            body_bytes=body,
        )
        assert status == 200
        signed_headers = client_inst.post.call_args.kwargs["headers"]
        assert signed_headers["Content-Type"] == "application/json"
        assert signed_headers["X-LoanLens-Signature"].startswith("sha256=")

        deliver_webhook_sync(
            url="https://hooks.example.com/status",
            secret=None,
            body_bytes=body,
        )
        unsigned_headers = client_inst.post.call_args.kwargs["headers"]
        assert "X-LoanLens-Signature" not in unsigned_headers


def test_enqueue_status_webhook_skips_when_unset_and_swallows_broker_errors():
    with (
        patch.object(webhooks_service.settings, "WEBHOOK_URL", None),
        patch("app.worker.celery_app.send_task") as send_mock,
    ):
        enqueue_status_webhook(
            application_id=uuid.uuid4(),
            external_ref=None,
            status="IN_REVIEW",
            risk_tier=2,
        )
        send_mock.assert_not_called()

    app_id = uuid.uuid4()
    with (
        patch.object(webhooks_service.settings, "WEBHOOK_URL", "https://hooks.example.com/ll"),
        patch("app.worker.celery_app.send_task", side_effect=RuntimeError("broker down")),
    ):
        # Must not propagate into workflow commits.
        enqueue_status_webhook(
            application_id=app_id,
            external_ref="REF-1",
            status="FAILED",
            risk_tier=None,
        )

    with (
        patch.object(webhooks_service.settings, "WEBHOOK_URL", "https://hooks.example.com/ll"),
        patch("app.worker.celery_app.send_task") as send_mock,
    ):
        enqueue_status_webhook(
            application_id=app_id,
            external_ref="REF-1",
            status="REFERRED_FOR_SANCTION",
            risk_tier=2,
        )
        send_mock.assert_called_once()
        task_name, kwargs = send_mock.call_args.args[0], send_mock.call_args.kwargs
        assert task_name == WEBHOOK_TASK
        assert kwargs["args"][0]["status"] == "REFERRED_FOR_SANCTION"


def test_webhook_task_retries_then_exhausts_gracefully():
    assert WEBHOOK_RETRY_COUNTDOWNS == (30, 120, 600)

    payload = build_status_webhook_payload(
        application_id=uuid.uuid4(),
        external_ref="EXT-1",
        status="IN_REVIEW",
        risk_tier=2,
    )

    with patch("app.tasks.webhooks.settings.WEBHOOK_URL", None):
        res_unset = deliver_status_webhook.run(payload)
    assert res_unset == {"delivered": False, "reason": "webhook_url_unset"}

    with (
        patch("app.tasks.webhooks.settings.WEBHOOK_URL", "https://hooks.example.com/ll"),
        patch("app.tasks.webhooks.settings.WEBHOOK_SECRET", "s3cr3t"),
        patch("app.tasks.webhooks.deliver_webhook_sync", return_value=202) as sync_mock,
    ):
        res_ok = deliver_status_webhook.run(payload)
    assert res_ok == {"delivered": True, "status_code": 202}
    sync_mock.assert_called_once()

    # Check exact backoff countdown on retry attempts 0, 1, 2 and clean stop at attempt 3.
    for attempt, expected_countdown in enumerate(WEBHOOK_RETRY_COUNTDOWNS):
        fake_retry_exc = RuntimeError(f"retry-{attempt}")
        deliver_status_webhook.push_request(retries=attempt)
        try:
            with (
                patch("app.tasks.webhooks.settings.WEBHOOK_URL", "https://hooks.example.com/ll"),
                patch(
                    "app.tasks.webhooks.deliver_webhook_sync",
                    side_effect=RuntimeError("timeout"),
                ),
                patch.object(
                    deliver_status_webhook, "retry", side_effect=fake_retry_exc
                ) as retry_mock,
            ):
                with pytest.raises(RuntimeError, match=f"retry-{attempt}"):
                    deliver_status_webhook.run(payload)
                assert retry_mock.call_args.kwargs["countdown"] == expected_countdown
        finally:
            deliver_status_webhook.pop_request()

    deliver_status_webhook.push_request(retries=len(WEBHOOK_RETRY_COUNTDOWNS))
    try:
        with (
            patch("app.tasks.webhooks.settings.WEBHOOK_URL", "https://hooks.example.com/ll"),
            patch(
                "app.tasks.webhooks.deliver_webhook_sync",
                side_effect=RuntimeError("still-down"),
            ),
        ):
            res_exhausted = deliver_status_webhook.run(payload)
        assert res_exhausted == {"delivered": False, "reason": "RuntimeError"}
    finally:
        deliver_status_webhook.pop_request()
