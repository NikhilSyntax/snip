import json
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import httpx
import pytest
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError
from sqlalchemy import event

from app.core.db import engine
from app.modules.links.cache import (
    DEFAULT_LINK_TTL_SECONDS,
    NEGATIVE_CACHE_TTL_SECONDS,
    TTL_JITTER_SECONDS,
    compute_link_ttl,
    link_cache_key,
)
from tests.conftest import AuthUserContext

pytestmark = pytest.mark.anyio


class FakeAsyncRedis:
    """In-memory async Redis stub tracking stored values and TTLs."""

    def __init__(self) -> None:
        self.store: dict[str, tuple[str, int | None]] = {}

    async def get(self, key: str) -> str | None:
        entry = self.store.get(key)
        return entry[0] if entry is not None else None

    async def set(self, key: str, value: str, ex: int | None = None) -> bool:
        self.store[key] = (value, ex)
        return True

    async def delete(self, *keys: str) -> int:
        removed = 0
        for key in keys:
            if key in self.store:
                del self.store[key]
                removed += 1
        return removed


class BrokenAsyncRedis:
    """Stub simulating a Redis outage (raises ConnectionError/TimeoutError)."""

    async def get(self, key: str) -> str | None:
        raise RedisConnectionError("Connection refused")

    async def set(self, key: str, value: str, ex: int | None = None) -> bool:
        raise RedisTimeoutError("Timed out")

    async def delete(self, *keys: str) -> int:
        raise RedisConnectionError("Connection refused")


# ==================================================
# 1. UNIT TESTS: KEY NAMING & TTL RULES
# ==================================================


def test_link_cache_key_format():
    assert link_cache_key("aZ3kQ9p") == "link:aZ3kQ9p"


def test_compute_link_ttl_defaults_and_expiry_cap():
    now = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)

    # No expiry -> ~1 hour (with up to TTL_JITTER_SECONDS subtracted)
    ttl_no_expiry = compute_link_ttl(expires_at=None, now=now, jitter=True)
    assert ttl_no_expiry is not None
    min_ttl = DEFAULT_LINK_TTL_SECONDS - TTL_JITTER_SECONDS
    assert min_ttl <= ttl_no_expiry <= DEFAULT_LINK_TTL_SECONDS

    # Expiry far in the future (30 days) -> capped at ~1 hour
    far_expiry = now + timedelta(days=30)
    ttl_far = compute_link_ttl(expires_at=far_expiry, now=now, jitter=False)
    assert ttl_far == DEFAULT_LINK_TTL_SECONDS

    # Expiry sooner than 1 hour (120s) -> capped at remaining 120s
    near_expiry = now + timedelta(seconds=120)
    ttl_near = compute_link_ttl(expires_at=near_expiry, now=now, jitter=True)
    assert ttl_near == 120

    # Already expired -> None (must not cache as active)
    past_expiry = now - timedelta(seconds=5)
    assert compute_link_ttl(expires_at=past_expiry, now=now) is None


# ==================================================
# 2. INTEGRATION TESTS: CACHE-ASIDE, NEGATIVE CACHE, INVALIDATION & OUTAGE
# ==================================================


async def test_redirect_cache_miss_then_hit_runs_no_sql(
    client: httpx.AsyncClient, verified_user: AuthUserContext
):
    """First redirect hits Postgres and caches; second redirect runs zero SQL."""
    fake_redis = FakeAsyncRedis()

    with patch("app.modules.links.cache.get_redis", return_value=fake_redis):
        created = (
            await verified_user.client.post(
                "/api/v1/links",
                headers=verified_user.cookie_headers,
                json={"url": "https://example.com/cached-target"},
            )
        ).json()
        code = created["code"]

        sql_statements: list[str] = []

        def _count_sql(_conn, _cursor, statement, _parameters, _context, _executemany):
            sql_statements.append(statement)

        event.listen(engine.sync_engine, "before_cursor_execute", _count_sql)
        try:
            # 1st redirect: cache miss -> queries Postgres & stores in Redis
            res1 = await client.get(f"/{code}", follow_redirects=False)
            assert res1.status_code == 302
            assert res1.headers["location"] == "https://example.com/cached-target"
            assert len(sql_statements) >= 1

            # Verify cached JSON structure & TTL
            cache_key = link_cache_key(code)
            assert cache_key in fake_redis.store
            raw_json, ttl = fake_redis.store[cache_key]
            payload = json.loads(raw_json)
            assert payload["missing"] is False
            assert payload["id"] == created["id"]
            assert payload["owner_id"] == verified_user.user.id
            assert payload["target_url"] == "https://example.com/cached-target"
            assert ttl is not None and ttl <= DEFAULT_LINK_TTL_SECONDS

            # 2nd redirect: cache hit -> zero queries against the links table!
            sql_statements.clear()
            res2 = await client.get(f"/{code}", follow_redirects=False)
            assert res2.status_code == 302
            assert res2.headers["location"] == "https://example.com/cached-target"
            link_queries = [s for s in sql_statements if "from links" in s.lower()]
            assert link_queries == []
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", _count_sql)


async def test_negative_caching_for_unknown_codes(client: httpx.AsyncClient):
    """Unknown codes are negatively cached (~60s) so repeated 404s run zero SQL."""
    fake_redis = FakeAsyncRedis()
    unknown_code = f"missing_{uuid.uuid4().hex[:8]}"

    with patch("app.modules.links.cache.get_redis", return_value=fake_redis):
        sql_statements: list[str] = []

        def _count_sql(_conn, _cursor, statement, _parameters, _context, _executemany):
            sql_statements.append(statement)

        event.listen(engine.sync_engine, "before_cursor_execute", _count_sql)
        try:
            # 1st lookup: hits Postgres, caches missing marker for 60s
            res1 = await client.get(f"/{unknown_code}", follow_redirects=False)
            assert res1.status_code == 404
            assert len(sql_statements) >= 1

            raw_json, ttl = fake_redis.store[link_cache_key(unknown_code)]
            assert json.loads(raw_json) == {"missing": True}
            assert ttl == NEGATIVE_CACHE_TTL_SECONDS

            # 2nd lookup: answered from negative cache with zero SQL
            sql_statements.clear()
            res2 = await client.get(f"/{unknown_code}", follow_redirects=False)
            assert res2.status_code == 404
            assert sql_statements == []
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", _count_sql)


async def test_cache_invalidation_on_update_delete_and_custom_alias(
    client: httpx.AsyncClient, verified_user: AuthUserContext
):
    """
    - Creating a custom alias clears any prior negative-cache entry.
    - Updating a link invalidates cache so redirects return new target immediately.
    - Deleting a link invalidates cache so redirects return 404 immediately.
    """
    fake_redis = FakeAsyncRedis()
    alias = f"alias_{uuid.uuid4().hex[:8]}"
    cache_key = link_cache_key(alias)

    with patch("app.modules.links.cache.get_redis", return_value=fake_redis):
        # 1. Probe missing alias -> negatively cached
        probe_res = await client.get(f"/{alias}", follow_redirects=False)
        assert probe_res.status_code == 404
        assert json.loads(fake_redis.store[cache_key][0]) == {"missing": True}

        # 2. Create link with that custom alias -> invalidates negative cache
        create_res = await verified_user.client.post(
            "/api/v1/links",
            headers=verified_user.cookie_headers,
            json={"url": "https://v1.example.com/path", "alias": alias},
        )
        assert create_res.status_code == 201
        assert cache_key not in fake_redis.store

        # Redirect works and caches v1
        r1 = await client.get(f"/{alias}", follow_redirects=False)
        assert r1.status_code == 302
        assert r1.headers["location"] == "https://v1.example.com/path"
        assert cache_key in fake_redis.store

        # 3. Update link -> invalidates cache immediately
        patch_res = await verified_user.client.patch(
            f"/api/v1/links/{alias}",
            headers=verified_user.cookie_headers,
            json={"url": "https://v2.example.com/updated"},
        )
        assert patch_res.status_code == 200
        assert cache_key not in fake_redis.store

        # Redirect immediately reflects v2
        r2 = await client.get(f"/{alias}", follow_redirects=False)
        assert r2.status_code == 302
        assert r2.headers["location"] == "https://v2.example.com/updated"
        assert cache_key in fake_redis.store

        # 4. Delete link -> invalidates cache immediately
        del_res = await verified_user.client.delete(
            f"/api/v1/links/{alias}",
            headers=verified_user.cookie_headers,
        )
        assert del_res.status_code == 204
        assert cache_key not in fake_redis.store

        # Redirect immediately returns 404
        r3 = await client.get(f"/{alias}", follow_redirects=False)
        assert r3.status_code == 404


async def test_snip_survives_redis_outage(
    client: httpx.AsyncClient, verified_user: AuthUserContext
):
    """Redirects and mutations fall back to Postgres when Redis fails."""
    broken_redis = BrokenAsyncRedis()

    with patch("app.modules.links.cache.get_redis", return_value=broken_redis):
        created = (
            await verified_user.client.post(
                "/api/v1/links",
                headers=verified_user.cookie_headers,
                json={"url": "https://resilient.example.com/ok"},
            )
        ).json()
        code = created["code"]

        # Redirect still succeeds via Postgres fallback
        res = await client.get(f"/{code}", follow_redirects=False)
        assert res.status_code == 302
        assert res.headers["location"] == "https://resilient.example.com/ok"

        # Unknown code still returns 404 cleanly
        missing_code = f"/missing_{uuid.uuid4().hex[:6]}"
        res_404 = await client.get(missing_code, follow_redirects=False)
        assert res_404.status_code == 404

        # Update and delete still succeed
        upd = await verified_user.client.patch(
            f"/api/v1/links/{code}",
            headers=verified_user.cookie_headers,
            json={"url": "https://resilient.example.com/v2"},
        )
        assert upd.status_code == 200

        res_v2 = await client.get(f"/{code}", follow_redirects=False)
        assert res_v2.status_code == 302
        assert res_v2.headers["location"] == "https://resilient.example.com/v2"

        delete_res = await verified_user.client.delete(
            f"/api/v1/links/{code}",
            headers=verified_user.cookie_headers,
        )
        assert delete_res.status_code == 204
