from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

WebhookEventType = Literal["link.milestone", "webhook.test"]
DeliveryStatus = Literal["pending", "delivered", "failed"]


class WebhookCreate(BaseModel):
    """Payload to register a new webhook subscription."""

    url: str = Field(min_length=8, max_length=2048)
    events: list[WebhookEventType] = Field(
        default=["link.milestone"],
        min_length=1,
        description="Event types to subscribe to",
    )


class WebhookSubscriptionCreateOut(BaseModel):
    """Returned once when creating a webhook; includes the signing secret."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    url: str
    events: list[str]
    is_active: bool
    secret: str
    created_at: datetime


class WebhookSubscriptionOut(BaseModel):
    """Public representation of a webhook subscription (never exposes secret)."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    url: str
    events: list[str]
    is_active: bool
    created_at: datetime
    updated_at: datetime


class WebhookDeliveryOut(BaseModel):
    """Single webhook delivery attempt log entry."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    subscription_id: int
    event_id: str
    event_type: str
    payload: dict[str, Any]
    status: str
    attempts: int
    response_status: int | None
    last_error: str | None
    next_attempt_at: datetime | None
    delivered_at: datetime | None
    created_at: datetime
