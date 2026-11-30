import json
import logging
import math
import random
from dataclasses import dataclass
from datetime import UTC, datetime

from redis.exceptions import RedisError

from app.core.redis import get_redis
from app.modules.links.models import Link

logger = logging.getLogger(__name__)

DEFAULT_LINK_TTL_SECONDS = 3600  # 1 hour
TTL_JITTER_SECONDS = 60  # Subtract up to 60s jitter to avoid cache stampedes
NEGATIVE_CACHE_TTL_SECONDS = 60  # ~1 minute for missing codes


@dataclass(frozen=True)
class CachedLink:
    """Typed representation of a cached link entry or negative-cache marker."""

    missing: bool
    id: int | None = None
    owner_id: int | None = None
    target_url: str | None = None
    expires_at: datetime | None = None


def link_cache_key(code: str) -> str:
    """Canonical Redis key name for a shortened link code."""
    return f"link:{code}"


def compute_link_ttl(
    expires_at: datetime | None,
    now: datetime | None = None,
    jitter: bool = True,
) -> int | None:
    """
    Calculate the cache TTL in seconds.
    - Defaults to 1 hour (with optional negative jitter to mitigate stampedes).
    - Never exceeds the link's own expires_at.
    - Returns None if the link is already expired.
    """
    current_time = now or datetime.now(UTC)

    base_ttl = DEFAULT_LINK_TTL_SECONDS
    if jitter:
        base_ttl = max(1, base_ttl - random.randint(0, TTL_JITTER_SECONDS))

    if expires_at is None:
        return base_ttl

    # Ensure timezone awareness for subtraction
    exp = (
        expires_at if expires_at.tzinfo is not None else expires_at.replace(tzinfo=UTC)
    )
    remaining_seconds = math.floor((exp - current_time).total_seconds())
    if remaining_seconds <= 0:
        return None

    return min(base_ttl, remaining_seconds)


async def get_cached_link(code: str) -> CachedLink | None:
    """
    Look up a link in Redis by code.
    Returns:
        - CachedLink(missing=False, ...) on cache hit
        - CachedLink(missing=True) on negative-cache hit
        - None on cache miss or Redis outage
    """
    key = link_cache_key(code)
    try:
        raw = await get_redis().get(key)
    except (RedisError, OSError) as exc:
        logger.warning(
            "Redis GET failed for key %s; falling back to Postgres: %s",
            key,
            exc,
        )
        return None

    if raw is None:
        return None

    try:
        payload = json.loads(raw)
        if payload.get("missing") is True:
            return CachedLink(missing=True)

        expires_raw = payload.get("expires_at")
        expires_at = datetime.fromisoformat(expires_raw) if expires_raw else None

        return CachedLink(
            missing=False,
            id=int(payload["id"]),
            owner_id=int(payload["owner_id"]),
            target_url=str(payload["target_url"]),
            expires_at=expires_at,
        )
    except (ValueError, KeyError, TypeError) as exc:
        logger.warning("Corrupt cache entry for key %s (%s); ignoring.", key, exc)
        return None


async def set_cached_link(link: Link) -> None:
    """
    Store the redirect fields (id, owner_id, target_url, expires_at) in Redis
    with a TTL capped at the link's expiry.
    Fails silently (logged) if Redis is unavailable.
    """
    ttl = compute_link_ttl(link.expires_at)
    if ttl is None or ttl <= 0:
        return

    key = link_cache_key(link.code)
    payload = json.dumps(
        {
            "missing": False,
            "id": link.id,
            "owner_id": link.owner_id,
            "target_url": link.target_url,
            "expires_at": link.expires_at.isoformat() if link.expires_at else None,
        },
        separators=(",", ":"),
    )

    try:
        await get_redis().set(key, payload, ex=ttl)
    except (RedisError, OSError) as exc:
        logger.warning("Redis SET failed for key %s: %s", key, exc)


async def set_missing_link(code: str) -> None:
    """
    Negatively cache a non-existent code for ~1 minute so repeated lookups
    for unknown codes don't hammer Postgres.
    """
    key = link_cache_key(code)
    payload = json.dumps({"missing": True}, separators=(",", ":"))
    try:
        await get_redis().set(key, payload, ex=NEGATIVE_CACHE_TTL_SECONDS)
    except (RedisError, OSError) as exc:
        logger.warning("Redis negative-cache SET failed for key %s: %s", key, exc)


async def delete_cached_link(code: str) -> None:
    """Invalidate cache for a link (after update, delete, or custom alias create)."""
    key = link_cache_key(code)
    try:
        await get_redis().delete(key)
    except (RedisError, OSError) as exc:
        logger.warning("Redis DELETE failed for key %s: %s", key, exc)
