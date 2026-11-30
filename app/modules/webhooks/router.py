from fastapi import APIRouter, Depends, Query, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_session
from app.core.pagination import Page
from app.modules.auth import get_current_user, get_current_user_write
from app.modules.webhooks.schemas import (
    DeliveryStatus,
    WebhookCreate,
    WebhookDeliveryOut,
    WebhookSubscriptionCreateOut,
    WebhookSubscriptionOut,
)
from app.modules.webhooks.service import (
    list_deliveries,
    list_webhooks,
    register_webhook,
    remove_webhook,
    send_test_webhook,
)

router = APIRouter(
    prefix="/api/v1/webhooks",
    tags=["Webhooks"],
)


@router.post(
    "",
    response_model=WebhookSubscriptionCreateOut,
    status_code=status.HTTP_201_CREATED,
)
async def create_webhook_endpoint(
    data: WebhookCreate,
    current_user=Depends(get_current_user_write),
    session: AsyncSession = Depends(get_session),
) -> WebhookSubscriptionCreateOut:
    """Register a webhook subscription URL and return its signing secret once."""
    return await register_webhook(
        session,
        user_id=current_user.id,
        data=data,
    )


@router.get(
    "",
    response_model=Page[WebhookSubscriptionOut],
    status_code=status.HTTP_200_OK,
)
async def list_webhooks_endpoint(
    page: int = Query(default=1, ge=1, description="Page number (1-indexed)"),
    size: int = Query(default=20, ge=1, le=100, description="Items per page (max 100)"),
    current_user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> Page[WebhookSubscriptionOut]:
    """List webhook subscriptions owned by the current user."""
    return await list_webhooks(
        session,
        user_id=current_user.id,
        page=page,
        size=size,
    )


@router.delete(
    "/{subscription_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_webhook_endpoint(
    subscription_id: int,
    current_user=Depends(get_current_user_write),
    session: AsyncSession = Depends(get_session),
) -> Response:
    """Remove a webhook subscription (404 if not owned)."""
    await remove_webhook(
        session,
        subscription_id=subscription_id,
        user_id=current_user.id,
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/{subscription_id}/deliveries",
    response_model=Page[WebhookDeliveryOut],
    status_code=status.HTTP_200_OK,
)
async def list_webhook_deliveries_endpoint(
    subscription_id: int,
    page: int = Query(default=1, ge=1, description="Page number (1-indexed)"),
    size: int = Query(default=20, ge=1, le=100, description="Items per page (max 100)"),
    delivery_status: DeliveryStatus | None = Query(
        default=None,
        alias="status",
        description="Optional filter: pending, delivered, failed",
    ),
    current_user=Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> Page[WebhookDeliveryOut]:
    """List delivery attempt logs for a webhook subscription."""
    return await list_deliveries(
        session,
        subscription_id=subscription_id,
        user_id=current_user.id,
        page=page,
        size=size,
        status_filter=delivery_status,
    )


@router.post(
    "/{subscription_id}/test",
    response_model=WebhookDeliveryOut,
    status_code=status.HTTP_202_ACCEPTED,
)
async def test_webhook_endpoint(
    subscription_id: int,
    current_user=Depends(get_current_user_write),
    session: AsyncSession = Depends(get_session),
) -> WebhookDeliveryOut:
    """Enqueue a synthetic `webhook.test` delivery to verify an endpoint."""
    return await send_test_webhook(
        session,
        subscription_id=subscription_id,
        user_id=current_user.id,
    )
