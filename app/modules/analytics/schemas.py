from datetime import date, datetime

from pydantic import BaseModel


class DailyClickCount(BaseModel):
    """Number of clicks recorded on a specific UTC calendar date."""

    date: date
    clicks: int


class LinkStatsData(BaseModel):
    """Aggregated analytics summary for a link."""

    link_id: int
    total_clicks: int
    last_clicked_at: datetime | None
    clicks_by_day: list[DailyClickCount]
