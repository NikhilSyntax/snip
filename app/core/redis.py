from redis.asyncio import Redis, from_url

from app.core.config import settings

# Shared async Redis client configured from settings.
# Short timeouts ensure Snip fails fast and falls back to Postgres during Redis outages.
redis_client: Redis = from_url(
    settings.redis_url,
    encoding="utf-8",
    decode_responses=True,
    socket_connect_timeout=0.5,
    socket_timeout=0.5,
)


def get_redis() -> Redis:
    """Return the shared async Redis client."""
    return redis_client


async def close_redis() -> None:
    """Close the shared Redis client and release pool connections."""
    await redis_client.aclose()
