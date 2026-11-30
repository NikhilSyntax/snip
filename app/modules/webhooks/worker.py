import asyncio
import json
import logging
import time
from datetime import UTC, datetime

import httpx
from opentelemetry.trace import Status, StatusCode
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import engine
from app.core.olly import get_meter, get_tracer, setup_olly, shutdown_olly
from app.core.queue import Job, complete, dead_letter, retry_later
from app.core.worker import run_worker
from app.modules.webhooks.models import WebhookDelivery, WebhookSubscription
from app.modules.webhooks.service import WEBHOOK_DELIVERIES_QUEUE
from app.modules.webhooks.signing import sign

logger = logging.getLogger(__name__)
_tracer = get_tracer(__name__)
_meter = get_meter(__name__)
_webhook_deliveries = _meter.create_counter(
    "snip.webhooks.deliveries",
    description="Webhook delivery attempts by outcome",
)

DELIVERY_TIMEOUT_SECONDS = 5.0
BASE_RETRY_DELAY_SECONDS = 10  # 10s, 20s, 40s, 80s, 160s

_http_client: httpx.AsyncClient | None = None


def get_http_client() -> httpx.AsyncClient:
    """Return one shared async HTTP client with a 5-second timeout."""
    global _http_client
    if _http_client is None or _http_client.is_closed:
        _http_client = httpx.AsyncClient(timeout=DELIVERY_TIMEOUT_SECONDS)
    return _http_client


async def close_http_client() -> None:
    """Close the shared HTTP client cleanly on shutdown."""
    global _http_client
    if _http_client is not None and not _http_client.is_closed:
        await _http_client.aclose()
        _http_client = None


async def handle_delivery_job(session: AsyncSession, job: Job) -> None:
    """
    Deliver a signed webhook payload using the shared HTTP client.
    Any 2xx marks the delivery `delivered` and completes the job.
    Failures retry with doubling delay (10s, 20s, 40s...) and give up after 6 attempts.
    """
    delivery_id = int(job.payload["delivery_id"])
    delivery = await session.get(WebhookDelivery, delivery_id)
    if delivery is None:
        await complete(session, job.id, queue=WEBHOOK_DELIVERIES_QUEUE, commit=False)
        return

    subscription = await session.get(WebhookSubscription, delivery.subscription_id)
    if subscription is None or not subscription.is_active:
        delivery.status = "failed"
        delivery.last_error = "Subscription inactive or deleted."
        await complete(session, job.id, queue=WEBHOOK_DELIVERIES_QUEUE, commit=False)
        return

    timestamp = str(int(time.time()))
    body_bytes = json.dumps(delivery.payload, separators=(",", ":")).encode("utf-8")
    signature = sign(subscription.secret, timestamp, body_bytes)

    headers = {
        "Content-Type": "application/json",
        "X-Snip-Timestamp": timestamp,
        "X-Snip-Signature": signature,
        "X-Snip-Event": delivery.event_type,
        "X-Snip-Delivery": str(delivery.id),
    }

    delivery.attempts = job.attempts
    response_status: int | None = None
    error_message: str | None = None

    with _tracer.start_as_current_span(
        "webhooks.deliver",
        attributes={
            "webhook.delivery_id": delivery.id,
            "webhook.subscription_id": subscription.id,
            "webhook.attempt": job.attempts,
            "webhook.event_type": delivery.event_type,
        },
    ) as span:
        try:
            client = get_http_client()
            resp = await client.post(
                subscription.url, content=body_bytes, headers=headers
            )
            response_status = resp.status_code
            span.set_attribute("http.status_code", resp.status_code)
            if 200 <= resp.status_code < 300:
                delivery.status = "delivered"
                delivery.response_status = resp.status_code
                delivery.last_error = None
                delivery.next_attempt_at = None
                delivery.delivered_at = datetime.now(UTC)
                await complete(
                    session, job.id, queue=WEBHOOK_DELIVERIES_QUEUE, commit=False
                )
                _webhook_deliveries.add(1, {"outcome": "delivered"})
                if job.attempts > 1:
                    logger.info(
                        "Webhook delivery %s succeeded after retry "
                        "(attempt %s, status=%s).",
                        delivery.id,
                        job.attempts,
                        resp.status_code,
                    )
                else:
                    logger.debug(
                        "Webhook delivery %s delivered (status=%s).",
                        delivery.id,
                        resp.status_code,
                    )
                return
            error_message = f"HTTP {resp.status_code}: {resp.text[:500]}"
            span.set_status(Status(StatusCode.ERROR, error_message))
        except httpx.HTTPError as exc:
            error_message = f"{type(exc).__name__}: {exc}"
            span.record_exception(exc)
            span.set_status(Status(StatusCode.ERROR, error_message))

    delivery.response_status = response_status
    delivery.last_error = (error_message or "Delivery failed.")[:2000]

    if job.attempts >= job.max_attempts:
        delivery.status = "failed"
        delivery.next_attempt_at = None
        await dead_letter(session, job, delivery.last_error, commit=False)
        _webhook_deliveries.add(1, {"outcome": "failed"})
        logger.error(
            "Webhook delivery %s failed permanently after %s attempts: %s",
            delivery.id,
            job.attempts,
            delivery.last_error,
        )
    else:
        delivery.status = "pending"
        next_run = await retry_later(
            session,
            job.id,
            delivery.last_error,
            queue=WEBHOOK_DELIVERIES_QUEUE,
            attempts=job.attempts,
            base_delay_seconds=BASE_RETRY_DELAY_SECONDS,
            commit=False,
        )
        delivery.next_attempt_at = next_run
        _webhook_deliveries.add(1, {"outcome": "retried"})
        logger.warning(
            "Webhook delivery %s attempt %s/%s failed (%s); scheduled retry at %s",
            delivery.id,
            job.attempts,
            job.max_attempts,
            delivery.last_error,
            next_run,
        )


async def _run() -> None:
    try:
        await run_worker(
            queue=WEBHOOK_DELIVERIES_QUEUE,
            handler=handle_delivery_job,
        )
    finally:
        await close_http_client()


def main() -> None:
    setup_olly("snip-webhook-worker", sync_engine=engine.sync_engine)
    try:
        asyncio.run(_run())
    finally:
        shutdown_olly()


if __name__ == "__main__":
    main()
