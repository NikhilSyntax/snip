import logging
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.analytics.repository import (
    fetch_link_stats,
    insert_click_event_and_upsert_stats,
)
from app.modules.analytics.schemas import LinkStatsData
from app.modules.webhooks import emit_event

logger = logging.getLogger(__name__)

CLICK_MILESTONES = frozenset({10, 100, 1_000, 10_000, 100_000, 1_000_000, 10_000_000})


def is_milestone(total_clicks: int) -> bool:
    """Return True when total_clicks lands exactly on a 10x click milestone."""
    return total_clicks in CLICK_MILESTONES


async def record_click(
    session: AsyncSession,
    payload: dict[str, Any],
) -> bool:
    """
    Record a single click from a queued click job payload and emit a
    `link.milestone` webhook event when total_clicks reaches a milestone.
    Idempotent when `event_id` is included in the payload.
    """
    link_id = int(payload["link_id"])
    owner_id = int(payload["owner_id"])

    raw_clicked_at = payload.get("clicked_at")
    if isinstance(raw_clicked_at, str):
        clicked_at = datetime.fromisoformat(raw_clicked_at)
    elif isinstance(raw_clicked_at, datetime):
        clicked_at = raw_clicked_at
    else:
        clicked_at = datetime.now(UTC)

    referrer = payload.get("referrer")
    user_agent = payload.get("user_agent")
    event_id = payload.get("event_id")
    code = payload.get("code")

    new_total = await insert_click_event_and_upsert_stats(
        session,
        link_id=link_id,
        owner_id=owner_id,
        clicked_at=clicked_at,
        referrer=str(referrer)[:2048] if referrer else None,
        user_agent=str(user_agent)[:1024] if user_agent else None,
        event_id=str(event_id)[:64] if event_id else None,
    )
    if new_total is None:
        return False

    if is_milestone(new_total):
        logger.info(
            "Click milestone reached link_id=%s owner_id=%s total_clicks=%s",
            link_id,
            owner_id,
            new_total,
        )
        event_data: dict[str, Any] = {
            "link_id": link_id,
            "total_clicks": new_total,
        }
        if code is not None:
            event_data["code"] = str(code)
        await emit_event(
            session,
            owner_id,
            "link.milestone",
            event_data,
            commit=False,
        )

    return True


async def get_stats(
    session: AsyncSession,
    link_id: int,
    *,
    days: int = 7,
) -> LinkStatsData:
    """Public analytics API: fetch total clicks, last click, and 7-day trend."""
    return await fetch_link_stats(session, link_id=link_id, days=days)
