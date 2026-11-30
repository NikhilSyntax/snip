import base64
import json
import math
from datetime import datetime

from pydantic import BaseModel, ConfigDict

from app.core.errors import BadRequestError


class Page[T](BaseModel):
    """Generic response envelope for offset-based pagination."""

    model_config = ConfigDict(from_attributes=True)

    items: list[T]
    total: int
    page: int
    size: int
    pages: int

    @classmethod
    def create(cls, items: list[T], total: int, page: int, size: int) -> "Page[T]":
        pages = math.ceil(total / size) if size > 0 else 0
        return cls(
            items=items,
            total=total,
            page=page,
            size=size,
            pages=pages,
        )


class CursorPage[T](BaseModel):
    """Generic response envelope for cursor-based (keyset) pagination."""

    model_config = ConfigDict(from_attributes=True)

    items: list[T]
    next_cursor: str | None = None


def encode_cursor(created_at: datetime, item_id: int) -> str:
    """Encode (created_at, id) tuple into an opaque URL-safe base64 string."""
    payload = {
        "created_at": created_at.isoformat(),
        "id": item_id,
    }
    raw_json = json.dumps(payload, separators=(",", ":"))
    return base64.urlsafe_b64encode(raw_json.encode("utf-8")).decode("utf-8")


def decode_cursor(cursor: str | None) -> tuple[datetime, int] | None:
    """
    Decode an opaque cursor into (created_at, id).
    Raises BadRequestError (HTTP 400) if the cursor is malformed or invalid.
    """
    if not cursor:
        return None

    try:
        raw_json = base64.urlsafe_b64decode(cursor.encode("utf-8")).decode("utf-8")
        data = json.loads(raw_json)
        if not isinstance(data, dict):
            raise ValueError("Cursor payload must be a JSON object.")

        created_at_str = data.get("created_at")
        item_id = data.get("id")

        if created_at_str is None or item_id is None:
            raise ValueError("Cursor missing required fields.")

        created_at = datetime.fromisoformat(created_at_str)
        return created_at, int(item_id)
    except Exception as exc:
        raise BadRequestError("Invalid cursor.") from exc
