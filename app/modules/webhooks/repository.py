from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.webhooks.models import WebhookDelivery, WebhookSubscription


async def create_subscription(
    session: AsyncSession,
    *,
    user_id: int,
    url: str,
    secret: str,
    events: list[str],
) -> WebhookSubscription:
    sub = WebhookSubscription(
        user_id=user_id,
        url=url,
        secret=secret,
        events=events,
        is_active=True,
    )
    session.add(sub)
    await session.commit()
    await session.refresh(sub)
    return sub


async def get_user_subscription(
    session: AsyncSession,
    *,
    subscription_id: int,
    user_id: int,
) -> WebhookSubscription | None:
    result = await session.execute(
        select(WebhookSubscription).where(
            WebhookSubscription.id == subscription_id,
            WebhookSubscription.user_id == user_id,
        )
    )
    return result.scalar_one_or_none()


async def count_user_subscriptions(session: AsyncSession, user_id: int) -> int:
    stmt = (
        select(func.count())
        .select_from(WebhookSubscription)
        .where(WebhookSubscription.user_id == user_id)
    )
    return (await session.execute(stmt)).scalar_one() or 0


async def list_user_subscriptions_paginated(
    session: AsyncSession,
    *,
    user_id: int,
    page: int,
    size: int,
) -> list[WebhookSubscription]:
    stmt = (
        select(WebhookSubscription)
        .where(WebhookSubscription.user_id == user_id)
        .order_by(WebhookSubscription.created_at.desc(), WebhookSubscription.id.desc())
        .offset((page - 1) * size)
        .limit(size)
    )
    return list((await session.execute(stmt)).scalars().all())


async def delete_subscription(
    session: AsyncSession,
    sub: WebhookSubscription,
) -> None:
    await session.delete(sub)
    await session.commit()


async def list_active_subscriptions_for_event(
    session: AsyncSession,
    *,
    user_id: int,
    event_type: str,
) -> list[WebhookSubscription]:
    stmt = select(WebhookSubscription).where(
        WebhookSubscription.user_id == user_id,
        WebhookSubscription.is_active.is_(True),
        WebhookSubscription.events.contains([event_type]),
    )
    return list((await session.execute(stmt)).scalars().all())


async def create_delivery(
    session: AsyncSession,
    *,
    subscription_id: int,
    user_id: int,
    event_id: str,
    event_type: str,
    payload: dict[str, Any],
) -> WebhookDelivery:
    delivery = WebhookDelivery(
        subscription_id=subscription_id,
        user_id=user_id,
        event_id=event_id,
        event_type=event_type,
        payload=payload,
        status="pending",
        attempts=0,
    )
    session.add(delivery)
    await session.flush()
    return delivery


async def count_subscription_deliveries(
    session: AsyncSession,
    *,
    subscription_id: int,
    status_filter: str | None = None,
) -> int:
    filters = [WebhookDelivery.subscription_id == subscription_id]
    if status_filter is not None:
        filters.append(WebhookDelivery.status == status_filter)
    stmt = select(func.count()).select_from(WebhookDelivery).where(*filters)
    return (await session.execute(stmt)).scalar_one() or 0


async def list_subscription_deliveries_paginated(
    session: AsyncSession,
    *,
    subscription_id: int,
    page: int,
    size: int,
    status_filter: str | None = None,
) -> list[WebhookDelivery]:
    filters = [WebhookDelivery.subscription_id == subscription_id]
    if status_filter is not None:
        filters.append(WebhookDelivery.status == status_filter)
    stmt = (
        select(WebhookDelivery)
        .where(*filters)
        .order_by(WebhookDelivery.created_at.desc(), WebhookDelivery.id.desc())
        .offset((page - 1) * size)
        .limit(size)
    )
    return list((await session.execute(stmt)).scalars().all())
