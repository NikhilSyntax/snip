from datetime import date, datetime

from pydantic import BaseModel, ConfigDict, Field, HttpUrl


class LinkCreate(BaseModel):
    """Payload for creating a new shortened link."""

    url: HttpUrl
    alias: str | None = Field(
        default=None,
        min_length=3,
        max_length=32,
        pattern=r"^[a-zA-Z0-9_-]+$",
        description="Optional custom alias (3-32 characters: letters, digits, -, _)",
    )
    expires_at: datetime | None = Field(
        default=None,
        description="Optional link expiration datetime",
    )


class LinkUpdate(BaseModel):
    """Payload for updating an existing link."""

    url: HttpUrl | None = Field(default=None, description="New target destination URL")
    expires_at: datetime | None = Field(
        default=None,
        description="Updated link expiration datetime (or None to clear)",
    )


class LinkOut(BaseModel):
    """Public representation of a shortened link."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    code: str
    target_url: str
    short_url: str
    owner_id: int
    expires_at: datetime | None
    created_at: datetime
    updated_at: datetime


class DailyClickOut(BaseModel):
    """Clicks recorded for a link on a given UTC day."""

    date: date
    clicks: int


class LinkStatsOut(BaseModel):
    """Click analytics summary returned by GET /api/v1/links/{code}/stats."""

    code: str
    total_clicks: int
    last_clicked_at: datetime | None
    clicks_by_day: list[DailyClickOut]
