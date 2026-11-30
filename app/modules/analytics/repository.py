from datetime import UTC, datetime, time, timedelta

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.analytics.models import ClickEvent, LinkStats
from app.modules.analytics.schemas import DailyClickCount, LinkStatsData


async def insert_click_event_and_upsert_stats(
    session: AsyncSession,
    *,
    link_id: int,
    owner_id: int,
    clicked_at: datetime,
    referrer: str | None = None,
    user_agent: str | None = None,
    event_id: str | None = None,
) -> int | None:
    """
    Idempotently record a click event and increment pre-aggregated link_stats.
    Returns the new total_clicks count, or None if duplicate event_id.
    """
    if event_id is not None:
        event_stmt = (
            pg_insert(ClickEvent)
            .values(
                link_id=link_id,
                owner_id=owner_id,
                clicked_at=clicked_at,
                referrer=referrer,
                user_agent=user_agent,
                event_id=event_id,
            )
            .on_conflict_do_nothing(index_elements=["event_id"])
            .returning(ClickEvent.id)
        )
        inserted_id = (await session.execute(event_stmt)).scalar_one_or_none()
        if inserted_id is None:
            return None
    else:
        session.add(
            ClickEvent(
                link_id=link_id,
                owner_id=owner_id,
                clicked_at=clicked_at,
                referrer=referrer,
                user_agent=user_agent,
            )
        )

    stats_stmt = (
        pg_insert(LinkStats)
        .values(
            link_id=link_id,
            owner_id=owner_id,
            total_clicks=1,
            last_clicked_at=clicked_at,
        )
        .on_conflict_do_update(
            index_elements=["link_id"],
            set_={
                "total_clicks": LinkStats.total_clicks + 1,
                "last_clicked_at": func.greatest(
                    func.coalesce(LinkStats.last_clicked_at, clicked_at),
                    clicked_at,
                ),
                "updated_at": func.now(),
            },
        )
        .returning(LinkStats.total_clicks)
    )
    new_total = (await session.execute(stats_stmt)).scalar_one()
    return int(new_total)


async def fetch_link_stats(
    session: AsyncSession,
    link_id: int,
    *,
    days: int = 7,
) -> LinkStatsData:
    """Fetch total clicks, last click time, and daily counts for the last N days."""
    stats_row = await session.get(LinkStats, link_id)
    total_clicks = stats_row.total_clicks if stats_row else 0
    last_clicked_at = stats_row.last_clicked_at if stats_row else None

    today_utc = datetime.now(UTC).date()
    start_date = today_utc - timedelta(days=days - 1)
    start_dt = datetime.combine(start_date, time.min, tzinfo=UTC)

    day_col = func.date(func.timezone("UTC", ClickEvent.clicked_at))
    rows = await session.execute(
        select(day_col.label("day"), func.count().label("cnt"))
        .where(
            ClickEvent.link_id == link_id,
            ClickEvent.clicked_at >= start_dt,
        )
        .group_by(day_col)
        .order_by(day_col.asc())
    )
    counts_map = {row.day: int(row.cnt) for row in rows.all()}

    clicks_by_day = [
        DailyClickCount(
            date=start_date + timedelta(days=offset),
            clicks=counts_map.get(start_date + timedelta(days=offset), 0),
        )
        for offset in range(days)
    ]

    return LinkStatsData(
        link_id=link_id,
        total_clicks=total_clicks,
        last_clicked_at=last_clicked_at,
        clicks_by_day=clicks_by_day,
    )
