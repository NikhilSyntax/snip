import ipaddress
import logging
import secrets
import socket
import uuid
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.errors import BadRequestError, NotFoundError
from app.core.pagination import Page
from app.core.queue import enqueue
from app.modules.webhooks.repository import (
    count_subscription_deliveries,
    count_user_subscriptions,
    create_delivery,
    create_subscription,
    delete_subscription,
    get_user_subscription,
    list_active_subscriptions_for_event,
    list_subscription_deliveries_paginated,
    list_user_subscriptions_paginated,
)
from app.modules.webhooks.schemas import (
    WebhookCreate,
    WebhookDeliveryOut,
    WebhookSubscriptionCreateOut,
    WebhookSubscriptionOut,
)

WEBHOOK_DELIVERIES_QUEUE = "webhook_deliveries"
WEBHOOK_MAX_ATTEMPTS = 6

_BLOCKED_HOSTNAMES = {"localhost", "localhost.localdomain"}
_BLOCKED_SUFFIXES = (".localhost", ".local", ".internal")


logger = logging.getLogger(__name__)


def _is_forbidden_ip(ip_str: str) -> bool:
    try:
        ip_obj = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    return (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    )


def validate_webhook_url(raw_url: str) -> str:
    """
    Validate webhook target URL against SSRF and insecure schemes.
    - Requires https:// in production (allows http:// only in local dev).
    - Rejects localhost, .local/.internal names, and private/loopback/link-local IPs.
    """
    parsed = urlparse(raw_url.strip())
    scheme = parsed.scheme.lower()
    is_prod = settings.base_url.startswith("https://")

    if scheme not in {"http", "https"}:
        raise BadRequestError("Webhook URL must use http or https.")
    if is_prod and scheme != "https":
        raise BadRequestError("Webhook URL must use https in production.")

    hostname = (parsed.hostname or "").lower().rstrip(".")
    if not hostname:
        raise BadRequestError("Webhook URL must include a valid hostname.")

    if not settings.allow_private_webhooks:
        if hostname in _BLOCKED_HOSTNAMES or hostname.endswith(_BLOCKED_SUFFIXES):
            raise BadRequestError("Webhook URL cannot target local or internal hosts.")

        if _is_forbidden_ip(hostname):
            raise BadRequestError(
                "Webhook URL cannot target private or loopback IP addresses."
            )

        # Resolve DNS if possible and ensure none of the A/AAAA records are private
        try:
            addr_info = socket.getaddrinfo(hostname, None)
            for item in addr_info:
                resolved_ip = item[4][0]
                if _is_forbidden_ip(resolved_ip):
                    raise BadRequestError(
                        "Webhook URL resolves to a private or loopback IP address."
                    )
        except socket.gaierror:
            # Do not fail registration solely on transient offline DNS in dev/tests
            pass

    return raw_url.strip()


async def register_webhook(
    session: AsyncSession,
    *,
    user_id: int,
    data: WebhookCreate,
) -> WebhookSubscriptionCreateOut:
    """Register a webhook subscription and return its signing secret once."""
    validated_url = validate_webhook_url(data.url)
    secret = f"whsec_{secrets.token_urlsafe(32)}"
    events = list(dict.fromkeys(data.events))

    sub = await create_subscription(
        session,
        user_id=user_id,
        url=validated_url,
        secret=secret,
        events=events,
    )
    logger.info(
        "Webhook subscription created subscription_id=%s user_id=%s events=%s",
        sub.id,
        user_id,
        events,
    )
    return WebhookSubscriptionCreateOut.model_validate(sub)


async def list_webhooks(
    session: AsyncSession,
    *,
    user_id: int,
    page: int = 1,
    size: int = 20,
) -> Page[WebhookSubscriptionOut]:
    total = await count_user_subscriptions(session, user_id)
    subs = await list_user_subscriptions_paginated(
        session, user_id=user_id, page=page, size=size
    )
    items = [WebhookSubscriptionOut.model_validate(sub) for sub in subs]
    return Page.create(items=items, total=total, page=page, size=size)


async def remove_webhook(
    session: AsyncSession,
    *,
    subscription_id: int,
    user_id: int,
) -> None:
    sub = await get_user_subscription(
        session, subscription_id=subscription_id, user_id=user_id
    )
    if sub is None:
        raise NotFoundError("Webhook subscription not found.")
    await delete_subscription(session, sub)


async def list_deliveries(
    session: AsyncSession,
    *,
    subscription_id: int,
    user_id: int,
    page: int = 1,
    size: int = 20,
    status_filter: str | None = None,
) -> Page[WebhookDeliveryOut]:
    sub = await get_user_subscription(
        session, subscription_id=subscription_id, user_id=user_id
    )
    if sub is None:
        raise NotFoundError("Webhook subscription not found.")

    total = await count_subscription_deliveries(
        session,
        subscription_id=subscription_id,
        status_filter=status_filter,
    )
    deliveries = await list_subscription_deliveries_paginated(
        session,
        subscription_id=subscription_id,
        page=page,
        size=size,
        status_filter=status_filter,
    )
    items = [WebhookDeliveryOut.model_validate(d) for d in deliveries]
    return Page.create(items=items, total=total, page=page, size=size)


def _build_event_payload(
    event_type: str, data: dict[str, Any]
) -> tuple[str, dict[str, Any]]:
    event_id = f"evt_{uuid.uuid4().hex}"
    payload = {
        "id": event_id,
        "type": event_type,
        "created_at": datetime.now(UTC).isoformat(),
        "data": data,
    }
    return event_id, payload


async def emit_event(
    session: AsyncSession,
    user_id: int,
    event_type: str,
    data: dict[str, Any],
    *,
    commit: bool = False,
) -> list[int]:
    """
    Public API: create pending WebhookDelivery rows for all active matching
    subscriptions belonging to `user_id` and enqueue delivery jobs.
    """
    subscriptions = await list_active_subscriptions_for_event(
        session, user_id=user_id, event_type=event_type
    )
    if not subscriptions:
        return []

    event_id, payload = _build_event_payload(event_type, data)
    delivery_ids: list[int] = []

    for sub in subscriptions:
        delivery = await create_delivery(
            session,
            subscription_id=sub.id,
            user_id=user_id,
            event_id=event_id,
            event_type=event_type,
            payload=payload,
        )
        await enqueue(
            session,
            WEBHOOK_DELIVERIES_QUEUE,
            {"delivery_id": delivery.id},
            max_attempts=WEBHOOK_MAX_ATTEMPTS,
            commit=False,
        )
        delivery_ids.append(delivery.id)

    if commit:
        await session.commit()

    return delivery_ids


async def send_test_webhook(
    session: AsyncSession,
    *,
    subscription_id: int,
    user_id: int,
) -> WebhookDeliveryOut:
    """Queue a synthetic `webhook.test` delivery for a specific subscription."""
    sub = await get_user_subscription(
        session, subscription_id=subscription_id, user_id=user_id
    )
    if sub is None:
        raise NotFoundError("Webhook subscription not found.")

    event_id, payload = _build_event_payload(
        "webhook.test",
        {"subscription_id": sub.id, "message": "Test webhook from Snip."},
    )
    delivery = await create_delivery(
        session,
        subscription_id=sub.id,
        user_id=user_id,
        event_id=event_id,
        event_type="webhook.test",
        payload=payload,
    )
    await enqueue(
        session,
        WEBHOOK_DELIVERIES_QUEUE,
        {"delivery_id": delivery.id},
        max_attempts=WEBHOOK_MAX_ATTEMPTS,
        commit=False,
    )
    await session.commit()
    await session.refresh(delivery)
    return WebhookDeliveryOut.model_validate(delivery)
