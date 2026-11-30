import ipaddress
import logging
import math
import secrets
import time
from dataclasses import dataclass
from typing import Literal

from fastapi import Request, Response
from redis.exceptions import RedisError

from app.core.config import settings
from app.core.errors import TooManyRequestsError
from app.core.olly import get_meter
from app.core.redis import get_redis

logger = logging.getLogger(__name__)
_meter = get_meter(__name__)
_rate_limit_rejections = _meter.create_counter(
    "snip.rate_limit.rejections",
    description="Total requests rejected with HTTP 429",
)


@dataclass(frozen=True)
class RateLimitResult:
    """Outcome of a single rate-limit check."""

    allowed: bool
    limit: int
    remaining: int
    reset_after: int


def _matches_proxy_entry(ip_str: str, entries: set[str]) -> bool:
    """Return True if ip_str matches any exact IP or CIDR subnet in entries."""
    if ip_str in entries:
        return True
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return False

    for entry in entries:
        if entry == "*":
            continue
        try:
            if "/" in entry:
                if addr in ipaddress.ip_network(entry, strict=False):
                    return True
            elif addr == ipaddress.ip_address(entry):
                return True
        except ValueError:
            continue
    return False


def get_client_ip(
    request: Request,
    trusted_proxies: set[str] | None = None,
) -> str:
    """
    Extract client IP safely behind a reverse proxy.
    Uses `trusted_proxies` (defaults to `settings.trusted_proxy_entries`, supporting
    exact IPs, CIDRs like `10.0.0.0/8`, or `*` for PaaS edge routers).
    Walks X-Forwarded-For from right to left so spoofed left-hand hops are ignored.
    """
    direct_ip = request.client.host if request.client else "unknown"
    proxies = (
        settings.trusted_proxy_entries if trusted_proxies is None else trusted_proxies
    )
    if not proxies:
        return direct_ip

    wildcard = "*" in proxies
    if not wildcard and not _matches_proxy_entry(direct_ip, proxies):
        return direct_ip

    forwarded_for = request.headers.get("X-Forwarded-For")
    if forwarded_for:
        hops = [hop.strip() for hop in forwarded_for.split(",") if hop.strip()]
        if hops:
            if wildcard:
                return hops[0]
            # Walk right-to-left, skipping known proxy hops, to defeat client spoofing
            for hop in reversed(hops):
                if not _matches_proxy_entry(hop, proxies):
                    return hop
            return hops[0]

    real_ip = request.headers.get("X-Real-IP")
    if real_ip and real_ip.strip():
        return real_ip.strip()

    return direct_ip


async def hit(
    key: str,
    limit: int,
    window: int,
    *,
    fail_open: bool = True,
    now: float | None = None,
) -> RateLimitResult:
    """
    Fixed-window rate limiter backed by atomic Redis INCR.

    Key pattern: rl:{key}:{bucket}
    """
    current_time = now if now is not None else time.time()
    bucket = int(current_time // window)
    reset_after = max(1, window - int(current_time % window))
    redis_key = f"rl:{key}:{bucket}"

    try:
        redis = get_redis()
        count = int(await redis.incr(redis_key))
        if count == 1:
            await redis.expire(redis_key, window)
        else:
            ttl = int(await redis.ttl(redis_key))
            if ttl == -1:
                await redis.expire(redis_key, window)
    except (RedisError, OSError) as exc:
        if fail_open:
            logger.warning(
                "Redis rate-limit check failed for %s (%s); failing open.",
                redis_key,
                exc,
            )
            return RateLimitResult(
                allowed=True,
                limit=limit,
                remaining=limit,
                reset_after=reset_after,
            )
        logger.error(
            "Redis rate-limit check failed for %s (%s); failing closed.",
            redis_key,
            exc,
        )
        return RateLimitResult(
            allowed=False,
            limit=limit,
            remaining=0,
            reset_after=reset_after,
        )

    allowed = count <= limit
    remaining = max(0, limit - count)
    return RateLimitResult(
        allowed=allowed,
        limit=limit,
        remaining=remaining,
        reset_after=reset_after,
    )


async def hit_sliding_window(
    key: str,
    limit: int,
    window: int,
    *,
    fail_open: bool = True,
    now: float | None = None,
) -> RateLimitResult:
    """
    Sliding-window rate limiter backed by a Redis sorted set (ZSET) of timestamps.

    Key pattern: rl:sw:{key}
    Counts requests within [now - window, now] without fixed-clock boundary bursts.
    """
    current_time = now if now is not None else time.time()
    window_start = current_time - window
    redis_key = f"rl:sw:{key}"

    try:
        redis = get_redis()
        await redis.zremrangebyscore(redis_key, "-inf", window_start)
        current_count = int(await redis.zcard(redis_key))

        if current_count >= limit:
            oldest = await redis.zrange(redis_key, 0, 0, withscores=True)
            if oldest:
                oldest_score = float(oldest[0][1])
                reset_after = max(1, math.ceil((oldest_score + window) - current_time))
            else:
                reset_after = window
            return RateLimitResult(
                allowed=False,
                limit=limit,
                remaining=0,
                reset_after=reset_after,
            )

        member = f"{current_time}:{secrets.token_hex(4)}"
        await redis.zadd(redis_key, {member: current_time})
        await redis.expire(redis_key, window + 1)

        remaining = max(0, limit - (current_count + 1))
        return RateLimitResult(
            allowed=True,
            limit=limit,
            remaining=remaining,
            reset_after=window,
        )
    except (RedisError, OSError) as exc:
        if fail_open:
            logger.warning(
                "Redis sliding-window check failed for %s (%s); failing open.",
                redis_key,
                exc,
            )
            return RateLimitResult(
                allowed=True,
                limit=limit,
                remaining=limit,
                reset_after=window,
            )
        logger.error(
            "Redis sliding-window check failed for %s (%s); failing closed.",
            redis_key,
            exc,
        )
        return RateLimitResult(
            allowed=False,
            limit=limit,
            remaining=0,
            reset_after=window,
        )


def apply_rate_limit_headers(response: Response, result: RateLimitResult) -> None:
    """Attach standard rate-limit quota headers to a response."""
    response.headers["X-RateLimit-Limit"] = str(result.limit)
    response.headers["X-RateLimit-Remaining"] = str(result.remaining)


async def enforce_rate_limit(
    *,
    key: str,
    limit: int,
    window: int,
    response: Response,
    fail_open: bool = True,
    algorithm: Literal["fixed", "sliding"] = "fixed",
) -> RateLimitResult:
    """
    Execute rate-limit check, attach quota headers, and raise HTTP 429 on exhaustion.
    """
    if algorithm == "sliding":
        result = await hit_sliding_window(
            key=key,
            limit=limit,
            window=window,
            fail_open=fail_open,
        )
    else:
        result = await hit(
            key=key,
            limit=limit,
            window=window,
            fail_open=fail_open,
        )

    apply_rate_limit_headers(response, result)

    if not result.allowed:
        _rate_limit_rejections.add(1, {"algorithm": algorithm})
        logger.warning(
            "Rate limit exceeded for key=%s limit=%s window=%ss",
            key,
            limit,
            window,
        )
        raise TooManyRequestsError(
            message="Rate limit exceeded. Please try again later.",
            retry_after=result.reset_after,
            limit=result.limit,
        )

    return result
