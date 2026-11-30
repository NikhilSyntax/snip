import uuid
from unittest.mock import patch

import httpx
import pytest
from redis.exceptions import ConnectionError as RedisConnectionError
from starlette.requests import Request

from app.core.rate_limit import get_client_ip, hit, hit_sliding_window
from tests.conftest import AuthUserContext

pytestmark = pytest.mark.anyio


class FakeRateLimitRedis:
    """In-memory async Redis stub supporting counters and sorted sets."""

    def __init__(self) -> None:
        self.counters: dict[str, int] = {}
        self.ttls: dict[str, int] = {}
        self.zsets: dict[str, dict[str, float]] = {}

    async def incr(self, key: str) -> int:
        val = self.counters.get(key, 0) + 1
        self.counters[key] = val
        return val

    async def ttl(self, key: str) -> int:
        return self.ttls.get(key, -1)

    async def expire(self, key: str, seconds: int) -> bool:
        self.ttls[key] = seconds
        return True

    async def zremrangebyscore(self, key: str, _min: str, max_score: float) -> int:
        zset = self.zsets.get(key)
        if not zset:
            return 0
        to_del = [m for m, score in zset.items() if score <= float(max_score)]
        for m in to_del:
            del zset[m]
        return len(to_del)

    async def zcard(self, key: str) -> int:
        return len(self.zsets.get(key, {}))

    async def zadd(self, key: str, mapping: dict[str, float]) -> int:
        zset = self.zsets.setdefault(key, {})
        added = 0
        for member, score in mapping.items():
            if member not in zset:
                added += 1
            zset[member] = float(score)
        return added

    async def zrange(
        self, key: str, start: int, end: int, withscores: bool = False
    ) -> list:
        zset = self.zsets.get(key, {})
        ordered = sorted(zset.items(), key=lambda item: item[1])
        slice_end = None if end == -1 else end + 1
        items = ordered[start:slice_end]
        if withscores:
            return items
        return [m for m, _ in items]


class BrokenRateLimitRedis:
    """Stub simulating Redis downtime."""

    async def incr(self, _key: str) -> int:
        raise RedisConnectionError("Redis offline")

    async def zremrangebyscore(self, _key: str, _min: str, _max: float) -> int:
        raise RedisConnectionError("Redis offline")


def _make_request(
    client_host: str = "198.51.100.10",
    headers: dict[str, str] | None = None,
) -> Request:
    raw_headers = [
        (k.lower().encode("latin-1"), v.encode("latin-1"))
        for k, v in (headers or {}).items()
    ]
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/",
        "headers": raw_headers,
        "client": (client_host, 12345),
    }
    return Request(scope)


# ==================================================
# 1. UNIT TESTS: FIXED WINDOW, SLIDING WINDOW, IP & OUTAGE
# ==================================================


async def test_fixed_window_and_boundary_burst():
    """Fixed window counts per clock bucket and allows boundary bursts."""
    fake_redis = FakeRateLimitRedis()

    with (
        patch("app.core.rate_limit.get_redis", return_value=fake_redis),
        patch("app.core.rate_limit.time.time", return_value=1_700_000_000.0),
    ):
        # 3 requests at t=59 (end of bucket 0) -> all succeed
        for expected_rem in (2, 1, 0):
            res = await hit("test:fixed", limit=3, window=60, now=59.0)
            assert res.allowed is True
            assert res.remaining == expected_rem
            assert res.reset_after == 1

        # 4th at t=59 is blocked
        blocked = await hit("test:fixed", limit=3, window=60, now=59.5)
        assert blocked.allowed is False
        assert blocked.remaining == 0

        # At t=60 (bucket 1), counter resets immediately -> 6 in 2 seconds!
        burst = await hit("test:fixed", limit=3, window=60, now=60.0)
        assert burst.allowed is True
        assert burst.remaining == 2


async def test_sliding_window_prevents_boundary_burst():
    """Sliding window prevents double-limit bursts across fixed boundaries."""
    fake_redis = FakeRateLimitRedis()

    with (
        patch("app.core.rate_limit.get_redis", return_value=fake_redis),
        patch("app.core.rate_limit.time.time", return_value=1_700_000_000.0),
    ):
        # 3 requests at t=59 -> allowed
        for expected_rem in (2, 1, 0):
            res = await hit_sliding_window("test:sw", limit=3, window=60, now=59.0)
            assert res.allowed is True
            assert res.remaining == expected_rem

        # Request at t=60 (1s later) is STILL blocked because 3 exist in [0, 60]
        blocked = await hit_sliding_window("test:sw", limit=3, window=60, now=60.0)
        assert blocked.allowed is False
        assert blocked.remaining == 0
        assert blocked.reset_after == 59

        # At t=119.1 (> 59 + 60), oldest entries have aged out -> allowed
        allowed = await hit_sliding_window("test:sw", limit=3, window=60, now=119.1)
        assert allowed.allowed is True
        assert allowed.remaining == 2


def test_get_client_ip_only_trusts_known_proxies():
    """Untrusted X-Forwarded-For headers must be ignored to prevent spoofing."""
    spoofed = _make_request(
        client_host="203.0.113.50",
        headers={"X-Forwarded-For": "1.2.3.4"},
    )
    assert get_client_ip(spoofed, trusted_proxies={"10.0.0.1"}) == "203.0.113.50"

    proxied = _make_request(
        client_host="10.0.0.1",
        headers={"X-Forwarded-For": "198.51.100.77, 10.0.0.1"},
    )
    assert get_client_ip(proxied, trusted_proxies={"10.0.0.1"}) == "198.51.100.77"

    # Spoofed left-hand header appended by a trusted CIDR proxy is ignored
    cidr_proxied = _make_request(
        client_host="10.24.5.9",
        headers={"X-Forwarded-For": "1.2.3.4, 198.51.100.88, 10.24.5.9"},
    )
    assert (
        get_client_ip(cidr_proxied, trusted_proxies={"10.0.0.0/8"}) == "198.51.100.88"
    )


def test_get_client_ip_uses_configured_trusted_proxies(monkeypatch):
    """Calls without explicit trusted_proxies honor settings.trusted_proxies."""
    from app.core.config import settings

    monkeypatch.setattr(settings, "trusted_proxies", "172.16.0.0/12")
    req = _make_request(
        client_host="172.18.0.4",
        headers={"X-Forwarded-For": "203.0.113.99, 172.18.0.4"},
    )
    assert get_client_ip(req) == "203.0.113.99"


async def test_rate_limiter_fail_open_and_fail_closed():
    """Verify both fail-open and fail-closed policies during Redis outages."""
    broken = BrokenRateLimitRedis()

    with patch("app.core.rate_limit.get_redis", return_value=broken):
        open_res = await hit("outage", limit=10, window=60, fail_open=True)
        assert open_res.allowed is True
        assert open_res.remaining == 10

        closed_res = await hit("outage", limit=10, window=60, fail_open=False)
        assert closed_res.allowed is False
        assert closed_res.remaining == 0

        sw_open = await hit_sliding_window(
            "outage", limit=10, window=60, fail_open=True
        )
        assert sw_open.allowed is True


# ==================================================
# 2. ENDPOINT INTEGRATION TESTS
# ==================================================


async def test_links_create_and_api_rate_limits(verified_user: AuthUserContext):
    """Create link (30/min) and list/API calls (120/min) emit quota headers & 429."""
    fake_redis = FakeRateLimitRedis()

    with (
        patch("app.core.rate_limit.get_redis", return_value=fake_redis),
        patch("app.core.rate_limit.time.time", return_value=1_700_000_000.0),
    ):
        # 1st create succeeds with X-RateLimit-* headers
        r1 = await verified_user.client.post(
            "/api/v1/links",
            headers=verified_user.cookie_headers,
            json={"url": "https://example.com/rl-0"},
        )
        assert r1.status_code == 201
        assert r1.headers["X-RateLimit-Limit"] == "30"
        assert r1.headers["X-RateLimit-Remaining"] == "29"

        # Exhaust remaining 29 creates
        for i in range(1, 30):
            r = await verified_user.client.post(
                "/api/v1/links",
                headers=verified_user.cookie_headers,
                json={"url": f"https://example.com/rl-{i}"},
            )
            assert r.status_code == 201

        # 31st create hits 429 Too Many Requests with Retry-After
        r_over = await verified_user.client.post(
            "/api/v1/links",
            headers=verified_user.cookie_headers,
            json={"url": "https://example.com/rl-30"},
        )
        assert r_over.status_code == 429
        assert r_over.json()["code"] == "TOO_MANY_REQUESTS"
        assert int(r_over.headers["Retry-After"]) >= 1
        assert r_over.headers["X-RateLimit-Limit"] == "30"
        assert r_over.headers["X-RateLimit-Remaining"] == "0"

        # Other API calls share the 120/min user quota
        api_1 = await verified_user.client.get("/api/v1/links")
        assert api_1.status_code == 200
        assert api_1.headers["X-RateLimit-Limit"] == "120"
        assert api_1.headers["X-RateLimit-Remaining"] == "119"

        # Pre-seed counter to limit (120) so next call hits 429
        for key in list(fake_redis.counters):
            if f"links:api:user:{verified_user.user.id}" in key:
                fake_redis.counters[key] = 120

        api_over = await verified_user.client.get("/api/v1/links")
        assert api_over.status_code == 429
        assert int(api_over.headers["Retry-After"]) >= 1


async def test_redirect_rate_limit_300_per_minute(
    client: httpx.AsyncClient, verified_user: AuthUserContext
):
    """Redirect endpoint limits by IP (300/min) and emits headers on 302 & 429."""
    fake_redis = FakeRateLimitRedis()

    with (
        patch("app.core.rate_limit.get_redis", return_value=fake_redis),
        patch("app.core.rate_limit.time.time", return_value=1_700_000_000.0),
    ):
        created = (
            await verified_user.client.post(
                "/api/v1/links",
                headers=verified_user.cookie_headers,
                json={"url": "https://example.com/redirect-rl"},
            )
        ).json()
        code = created["code"]

        r1 = await client.get(f"/{code}", follow_redirects=False)
        assert r1.status_code == 302
        assert r1.headers["X-RateLimit-Limit"] == "300"
        assert r1.headers["X-RateLimit-Remaining"] == "299"

        # Fast-forward redirect counter to 300
        for key in list(fake_redis.counters):
            if "links:redirect:ip:" in key:
                fake_redis.counters[key] = 300

        r_over = await client.get(f"/{code}", follow_redirects=False)
        assert r_over.status_code == 429
        assert int(r_over.headers["Retry-After"]) >= 1


async def test_auth_signup_login_and_forgot_password_rate_limits(
    client: httpx.AsyncClient,
):
    """Auth routes enforce IP/email limits (signup 5/h, login 10/15m, forgot 3/h)."""
    fake_redis = FakeRateLimitRedis()

    with (
        patch("app.core.rate_limit.get_redis", return_value=fake_redis),
        patch("app.core.rate_limit.time.time", return_value=1_700_000_000.0),
    ):
        # 1. Signup: 5 / hour per IP
        for i in range(5):
            email = f"rl_signup_{i}_{uuid.uuid4().hex[:6]}@example.com"
            res = await client.post(
                "/api/v1/auth/signup",
                json={"email": email, "password": "StrongPassword123!"},
            )
            assert res.status_code == 201
            assert res.headers["X-RateLimit-Limit"] == "5"
            assert res.headers["X-RateLimit-Remaining"] == str(4 - i)

        res_signup_over = await client.post(
            "/api/v1/auth/signup",
            json={
                "email": f"rl_signup_over_{uuid.uuid4().hex[:6]}@example.com",
                "password": "StrongPassword123!",
            },
        )
        assert res_signup_over.status_code == 429
        assert int(res_signup_over.headers["Retry-After"]) >= 1

        # 2. Forgot password: 3 / hour per email
        target_email = f"rl_forgot_{uuid.uuid4().hex[:6]}@example.com"
        for i in range(3):
            res = await client.post(
                "/api/v1/auth/forgot-password",
                json={"email": target_email},
            )
            assert res.status_code == 200
            assert res.headers["X-RateLimit-Limit"] == "3"
            assert res.headers["X-RateLimit-Remaining"] == str(2 - i)

        res_forgot_over = await client.post(
            "/api/v1/auth/forgot-password",
            json={"email": target_email},
        )
        assert res_forgot_over.status_code == 429
        assert int(res_forgot_over.headers["Retry-After"]) >= 1

        # 3. Login: 10 / 15m per email
        login_email = f"rl_login_{uuid.uuid4().hex[:6]}@example.com"
        for i in range(10):
            res = await client.post(
                "/api/v1/auth/login",
                json={"email": login_email, "password": "WrongPassword123!"},
            )
            assert res.status_code == 401
            assert res.headers["X-RateLimit-Limit"] == "10"
            assert res.headers["X-RateLimit-Remaining"] == str(9 - i)

        res_login_email_over = await client.post(
            "/api/v1/auth/login",
            json={"email": login_email, "password": "WrongPassword123!"},
        )
        assert res_login_email_over.status_code == 429
        assert int(res_login_email_over.headers["Retry-After"]) >= 1

        # 4. Login: 30 / 15m per IP across distinct emails
        for i in range(19):  # 11 requests already consumed on this IP above
            res = await client.post(
                "/api/v1/auth/login",
                json={
                    "email": f"other_{i}_{uuid.uuid4().hex[:4]}@example.com",
                    "password": "WrongPassword123!",
                },
            )
            assert res.status_code == 401

        res_login_ip_over = await client.post(
            "/api/v1/auth/login",
            json={
                "email": f"other_final_{uuid.uuid4().hex[:4]}@example.com",
                "password": "WrongPassword123!",
            },
        )
        assert res_login_ip_over.status_code == 429
        assert res_login_ip_over.headers["X-RateLimit-Limit"] == "30"
        assert int(res_login_ip_over.headers["Retry-After"]) >= 1
