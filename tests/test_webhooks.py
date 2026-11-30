import json
import time
from datetime import UTC, datetime
from unittest.mock import patch

import httpx
import pytest

from app.core.db import SessionFactory
from app.core.queue import make_job_due
from app.core.worker import process_one_batch
from app.modules.analytics.worker import CLICKS_QUEUE, handle_click_job
from app.modules.webhooks.models import WebhookDelivery
from app.modules.webhooks.service import WEBHOOK_DELIVERIES_QUEUE
from app.modules.webhooks.signing import sign, verify
from app.modules.webhooks.worker import handle_delivery_job
from examples import webhook_receiver
from tests.conftest import AuthUserContext

pytestmark = pytest.mark.anyio


# ==================================================
# 1. UNIT TESTS: HMAC SIGNING & REPLAY PROTECTION
# ==================================================


def test_signing_and_verify_tamper_and_replay_rejection():
    secret = "whsec_test_secret_12345"
    body = b'{"id":"evt_1","type":"link.milestone","data":{"total_clicks":10}}'
    now = 1_700_000_000.0
    ts = str(int(now))

    sig = sign(secret, ts, body)
    assert sig.startswith("sha256=")

    # Valid signature within tolerance
    assert verify(secret, ts, body, sig, now=now + 60) is True

    # Tampered body rejected
    tampered = b'{"id":"evt_1","type":"link.milestone","data":{"total_clicks":999}}'
    assert verify(secret, ts, tampered, sig, now=now + 10) is False

    # Wrong secret rejected
    assert verify("whsec_wrong", ts, body, sig, now=now + 10) is False

    # Old timestamp (> 5 minutes = 300s) rejected against replay
    assert verify(secret, ts, body, sig, now=now + 301) is False

    # Malformed signature / timestamp rejected
    assert verify(secret, "not-an-int", body, sig, now=now) is False
    assert verify(secret, ts, body, "bad_prefix", now=now) is False


async def test_example_receiver_rejects_tampered_body_and_old_timestamp(monkeypatch):
    secret = "whsec_example_receiver_secret"
    monkeypatch.setattr(webhook_receiver, "WEBHOOK_SECRET", secret)

    transport = httpx.ASGITransport(app=webhook_receiver.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://receiver") as rx:
        now = int(time.time())
        body = json.dumps({"id": "evt_demo", "type": "link.milestone"}).encode()
        sig = sign(secret, now, body)

        # Valid request succeeds
        ok = await rx.post(
            "/webhook",
            content=body,
            headers={
                "Content-Type": "application/json",
                "X-Snip-Timestamp": str(now),
                "X-Snip-Signature": sig,
            },
        )
        assert ok.status_code == 200
        assert ok.json()["received"] is True

        # Tampered body -> 401
        bad_body = await rx.post(
            "/webhook",
            content=b'{"id":"evt_tampered"}',
            headers={
                "Content-Type": "application/json",
                "X-Snip-Timestamp": str(now),
                "X-Snip-Signature": sig,
            },
        )
        assert bad_body.status_code == 401

        # Old timestamp (> 5 min ago) -> 401
        old_ts = now - 360
        old_sig = sign(secret, old_ts, body)
        stale = await rx.post(
            "/webhook",
            content=body,
            headers={
                "Content-Type": "application/json",
                "X-Snip-Timestamp": str(old_ts),
                "X-Snip-Signature": old_sig,
            },
        )
        assert stale.status_code == 401


# ==================================================
# 2. SUBSCRIPTION CRUD, SSRF PROTECTION & OWNERSHIP
# ==================================================


async def test_webhook_ssrf_url_validation(verified_user: AuthUserContext):
    bad_urls = [
        "http://localhost:9000/hook",
        "http://127.0.0.1:8000/hook",
        "http://10.0.0.1/internal",
        "http://192.168.1.50/hook",
        "http://169.254.169.254/latest/meta-data/",
        "ftp://hooks.example.com/hook",
    ]
    for bad_url in bad_urls:
        res = await verified_user.client.post(
            "/api/v1/webhooks",
            headers=verified_user.cookie_headers,
            json={"url": bad_url, "events": ["link.milestone"]},
        )
        assert res.status_code == 400, f"Expected SSRF block for {bad_url}"
        assert res.json()["code"] == "BAD_REQUEST"


async def test_webhook_crud_pagination_and_ownership(
    verified_user: AuthUserContext, unverified_user: AuthUserContext
):
    # Register subscription
    create_res = await verified_user.client.post(
        "/api/v1/webhooks",
        headers=verified_user.cookie_headers,
        json={"url": "https://hooks.example.com/snip", "events": ["link.milestone"]},
    )
    assert create_res.status_code == 201
    created = create_res.json()
    sub_id = created["id"]
    assert created["secret"].startswith("whsec_")

    # List subscriptions -> paginated, secret never exposed
    list_res = await verified_user.client.get("/api/v1/webhooks?page=1&size=10")
    assert list_res.status_code == 200
    page = list_res.json()
    assert page["total"] >= 1
    matching = [s for s in page["items"] if s["id"] == sub_id]
    assert len(matching) == 1
    assert "secret" not in matching[0]

    # Other user cannot inspect deliveries, test, or delete -> 404
    assert (
        await unverified_user.client.get(f"/api/v1/webhooks/{sub_id}/deliveries")
    ).status_code == 404
    assert (
        await unverified_user.client.post(
            f"/api/v1/webhooks/{sub_id}/test",
            headers=unverified_user.cookie_headers,
        )
    ).status_code == 404
    assert (
        await unverified_user.client.delete(
            f"/api/v1/webhooks/{sub_id}",
            headers=unverified_user.cookie_headers,
        )
    ).status_code == 404

    # Owner deletes -> 204
    del_res = await verified_user.client.delete(
        f"/api/v1/webhooks/{sub_id}",
        headers=verified_user.cookie_headers,
    )
    assert del_res.status_code == 204


# ==================================================
# 3. MILESTONE WEBHOOK DELIVERY & RETRIES
# ==================================================


async def test_ten_clicks_triggers_signed_milestone_webhook(
    client: httpx.AsyncClient, verified_user: AuthUserContext
):
    """Hitting 10 clicks emits link.milestone and delivers a signed HTTP POST."""
    # Register webhook
    sub = (
        await verified_user.client.post(
            "/api/v1/webhooks",
            headers=verified_user.cookie_headers,
            json={
                "url": "https://hooks.example.com/milestone",
                "events": ["link.milestone"],
            },
        )
    ).json()
    sub_id = sub["id"]
    secret = sub["secret"]

    # Create link
    link = (
        await verified_user.client.post(
            "/api/v1/links",
            headers=verified_user.cookie_headers,
            json={"url": "https://example.com/popular"},
        )
    ).json()
    code = link["code"]

    # First 9 clicks -> no milestone webhook emitted
    for _ in range(9):
        res = await client.get(f"/{code}", follow_redirects=False)
        assert res.status_code == 302

    while await process_one_batch(CLICKS_QUEUE, handle_click_job, batch_size=50) > 0:
        pass

    deliveries_9 = (
        await verified_user.client.get(f"/api/v1/webhooks/{sub_id}/deliveries")
    ).json()
    assert deliveries_9["total"] == 0

    # 10th click -> reaches milestone 10!
    res10 = await client.get(f"/{code}", follow_redirects=False)
    assert res10.status_code == 302

    while await process_one_batch(CLICKS_QUEUE, handle_click_job, batch_size=50) > 0:
        pass

    deliveries_10 = (
        await verified_user.client.get(f"/api/v1/webhooks/{sub_id}/deliveries")
    ).json()
    assert deliveries_10["total"] == 1
    delivery_row = deliveries_10["items"][0]
    assert delivery_row["status"] == "pending"
    assert delivery_row["event_type"] == "link.milestone"
    assert delivery_row["event_id"].startswith("evt_")
    assert delivery_row["payload"]["data"]["code"] == code
    assert delivery_row["payload"]["data"]["total_clicks"] == 10

    # Capture HTTP POST made by webhook delivery worker and verify its signature
    captured_requests: list[tuple[dict[str, str], bytes]] = []

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append((dict(request.headers), request.content))
        return httpx.Response(200, json={"ok": True})

    mock_client = httpx.AsyncClient(
        transport=httpx.MockTransport(_mock_handler), timeout=5.0
    )
    try:
        with patch(
            "app.modules.webhooks.worker.get_http_client", return_value=mock_client
        ):
            while (
                await process_one_batch(
                    WEBHOOK_DELIVERIES_QUEUE, handle_delivery_job, batch_size=20
                )
                > 0
            ):
                pass
    finally:
        await mock_client.aclose()

    assert len(captured_requests) >= 1
    req_headers, req_body = captured_requests[-1]
    assert verify(
        secret,
        req_headers["x-snip-timestamp"],
        req_body,
        req_headers["x-snip-signature"],
    )

    # Confirm delivery log updated to delivered
    after_deliveries = (
        await verified_user.client.get(
            f"/api/v1/webhooks/{sub_id}/deliveries?status=delivered"
        )
    ).json()
    assert after_deliveries["total"] == 1
    assert after_deliveries["items"][0]["attempts"] == 1
    assert after_deliveries["items"][0]["response_status"] == 200


async def test_down_receiver_retries_with_backoff_then_marks_failed(
    verified_user: AuthUserContext,
):
    """A failing receiver retries 6 times with doubling backoff then marks failed."""
    sub = (
        await verified_user.client.post(
            "/api/v1/webhooks",
            headers=verified_user.cookie_headers,
            json={
                "url": "https://down-receiver.example.com/hook",
                "events": ["webhook.test"],
            },
        )
    ).json()
    sub_id = sub["id"]

    # Send test event
    test_res = await verified_user.client.post(
        f"/api/v1/webhooks/{sub_id}/test",
        headers=verified_user.cookie_headers,
    )
    assert test_res.status_code == 202
    delivery_id = test_res.json()["id"]

    def _always_500(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="Upstream receiver crashed")

    mock_client = httpx.AsyncClient(
        transport=httpx.MockTransport(_always_500), timeout=5.0
    )

    try:
        with patch(
            "app.modules.webhooks.worker.get_http_client", return_value=mock_client
        ):
            # Attempts 1..5 -> pending with growing backoff (10s, 20s, 40s, 80s, 160s)
            previous_delay_seconds = 0.0
            for attempt in range(1, 6):
                # Drain pending batch for this delivery
                processed = await process_one_batch(
                    WEBHOOK_DELIVERIES_QUEUE, handle_delivery_job, batch_size=20
                )
                assert processed >= 1

                async with SessionFactory() as db:
                    d = await db.get(WebhookDelivery, delivery_id)
                    assert d is not None
                    assert d.status == "pending"
                    assert d.attempts == attempt
                    assert d.response_status == 500
                    assert "HTTP 500" in (d.last_error or "")
                    assert d.next_attempt_at is not None

                    remaining = (d.next_attempt_at - datetime.now(UTC)).total_seconds()
                    assert remaining > previous_delay_seconds
                    previous_delay_seconds = remaining * 0.5  # Next doubling is larger

                # Fast-forward pgmq visibility timeout for immediate next attempt
                from sqlalchemy import text

                async with SessionFactory() as db:
                    row = (
                        await db.execute(
                            text(
                                "SELECT msg_id FROM pgmq.q_webhook_deliveries "
                                "WHERE (message->>'delivery_id')::int = :did"
                            ),
                            {"did": delivery_id},
                        )
                    ).first()
                    assert row is not None
                    await make_job_due(db, WEBHOOK_DELIVERIES_QUEUE, int(row[0]))

            # Attempt 6 -> permanent failure (`status = 'failed'`)
            await process_one_batch(
                WEBHOOK_DELIVERIES_QUEUE, handle_delivery_job, batch_size=20
            )
    finally:
        await mock_client.aclose()

    # Verify delivery history endpoint filtered by status=failed
    failed_res = await verified_user.client.get(
        f"/api/v1/webhooks/{sub_id}/deliveries?status=failed"
    )
    assert failed_res.status_code == 200
    failed_page = failed_res.json()
    assert failed_page["total"] == 1
    failed_item = failed_page["items"][0]
    assert failed_item["id"] == delivery_id
    assert failed_item["status"] == "failed"
    assert failed_item["attempts"] == 6
    assert failed_item["response_status"] == 500
    assert failed_item["next_attempt_at"] is None
