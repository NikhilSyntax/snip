import uuid
from datetime import UTC, datetime, timedelta

import pytest

from tests.conftest import AuthUserContext

pytestmark = pytest.mark.anyio


# ==================================================
# 1. OFFSET PAGINATION TESTS (GET /api/v1/links)
# ==================================================


async def test_offset_pagination_defaults_and_shape(verified_user: AuthUserContext):
    """Default parameters return Page envelope with items, total, page, size, pages."""
    # Create 3 links
    for i in range(3):
        await verified_user.client.post(
            "/api/v1/links",
            headers=verified_user.cookie_headers,
            json={"url": f"https://example.com/page-test-{i}"},
        )

    res = await verified_user.client.get("/api/v1/links")
    assert res.status_code == 200
    data = res.json()

    assert "items" in data
    assert "total" in data
    assert "page" in data
    assert "size" in data
    assert "pages" in data

    assert data["page"] == 1
    assert data["size"] == 20
    assert data["total"] >= 3
    assert len(data["items"]) >= 3


async def test_offset_pagination_slicing(verified_user: AuthUserContext):
    """Test explicit page and size parameter slicing."""
    created_codes = []
    for i in range(5):
        created = (
            await verified_user.client.post(
                "/api/v1/links",
                headers=verified_user.cookie_headers,
                json={"url": f"https://example.com/slice-{i}"},
            )
        ).json()
        created_codes.append(created["code"])

    # Page 1, size 2
    res_p1 = await verified_user.client.get(
        "/api/v1/links?page=1&size=2&sort=-created_at"
    )
    assert res_p1.status_code == 200
    d1 = res_p1.json()
    assert d1["page"] == 1
    assert d1["size"] == 2
    assert len(d1["items"]) == 2

    # Page 2, size 2
    res_p2 = await verified_user.client.get(
        "/api/v1/links?page=2&size=2&sort=-created_at"
    )
    assert res_p2.status_code == 200
    d2 = res_p2.json()
    assert d2["page"] == 2
    assert len(d2["items"]) == 2

    # Items between page 1 and page 2 must be distinct
    p1_codes = {item["code"] for item in d1["items"]}
    p2_codes = {item["code"] for item in d2["items"]}
    assert p1_codes.isdisjoint(p2_codes)


async def test_offset_pagination_validation_errors(verified_user: AuthUserContext):
    """Invalid query parameters return 422 automatically."""
    # size > 100 capped
    res_cap = await verified_user.client.get("/api/v1/links?size=1000")
    assert res_cap.status_code == 422
    assert res_cap.json()["code"] == "VALIDATION_ERROR"

    # size < 1
    res_zero_size = await verified_user.client.get("/api/v1/links?size=0")
    assert res_zero_size.status_code == 422
    assert res_zero_size.json()["code"] == "VALIDATION_ERROR"

    # page < 1
    res_zero_page = await verified_user.client.get("/api/v1/links?page=0")
    assert res_zero_page.status_code == 422
    assert res_zero_page.json()["code"] == "VALIDATION_ERROR"

    # sort not in allow-list
    res_bad_sort = await verified_user.client.get(
        "/api/v1/links?sort=invalid_column;drop table"
    )
    assert res_bad_sort.status_code == 422
    assert res_bad_sort.json()["code"] == "VALIDATION_ERROR"


async def test_offset_pagination_filtering_and_search(verified_user: AuthUserContext):
    """Filter by search query q and expiration boolean."""
    tag = uuid.uuid4().hex[:6]
    target_match = f"https://target-match-{tag}.org/docs"
    target_other = f"https://unrelated-domain-{tag}.com"

    # Link 1: matching URL, active
    await verified_user.client.post(
        "/api/v1/links",
        headers=verified_user.cookie_headers,
        json={"url": target_match, "alias": f"search_{tag}_1"},
    )

    # Link 2: matching alias, expired
    past_expiry = (datetime.now(UTC) - timedelta(hours=2)).isoformat()
    await verified_user.client.post(
        "/api/v1/links",
        headers=verified_user.cookie_headers,
        json={
            "url": target_other,
            "alias": f"search_{tag}_2",
            "expires_at": past_expiry,
        },
    )

    # 1. Search for unique tag in q -> should find both
    res_q = await verified_user.client.get(f"/api/v1/links?q={tag}")
    assert res_q.status_code == 200
    items_q = res_q.json()["items"]
    assert len(items_q) == 2

    # 2. Search tag + expired=false -> only active link
    res_active = await verified_user.client.get(f"/api/v1/links?q={tag}&expired=false")
    assert res_active.status_code == 200
    items_active = res_active.json()["items"]
    assert len(items_active) == 1
    assert items_active[0]["code"] == f"search_{tag}_1"

    # 3. Search tag + expired=true -> only expired link
    res_exp = await verified_user.client.get(f"/api/v1/links?q={tag}&expired=true")
    assert res_exp.status_code == 200
    items_exp = res_exp.json()["items"]
    assert len(items_exp) == 1
    assert items_exp[0]["code"] == f"search_{tag}_2"


async def test_offset_pagination_sorting(verified_user: AuthUserContext):
    """Sorting by code ascending and descending."""
    tag = uuid.uuid4().hex[:6]
    alias_a = f"a_{tag}"
    alias_z = f"z_{tag}"

    await verified_user.client.post(
        "/api/v1/links",
        headers=verified_user.cookie_headers,
        json={"url": "https://example.com/a", "alias": alias_a},
    )
    await verified_user.client.post(
        "/api/v1/links",
        headers=verified_user.cookie_headers,
        json={"url": "https://example.com/z", "alias": alias_z},
    )

    # Sort code asc
    res_asc = await verified_user.client.get(f"/api/v1/links?q={tag}&sort=code")
    assert res_asc.status_code == 200
    items_asc = res_asc.json()["items"]
    assert items_asc[0]["code"] == alias_a
    assert items_asc[1]["code"] == alias_z

    # Sort code desc
    res_desc = await verified_user.client.get(f"/api/v1/links?q={tag}&sort=-code")
    assert res_desc.status_code == 200
    items_desc = res_desc.json()["items"]
    assert items_desc[0]["code"] == alias_z
    assert items_desc[1]["code"] == alias_a


# ==================================================
# 2. CURSOR PAGINATION TESTS (GET /api/v1/links/feed)
# ==================================================


async def test_cursor_pagination_complete_traversal_no_duplicates(
    verified_user: AuthUserContext,
):
    """Cursor pagination returns every link once without gaps or duplicates."""
    tag = uuid.uuid4().hex[:6]
    total_to_create = 7
    created_codes = []

    for i in range(total_to_create):
        alias = f"feed_{tag}_{i:02d}"
        await verified_user.client.post(
            "/api/v1/links",
            headers=verified_user.cookie_headers,
            json={"url": f"https://example.com/feed/{i}", "alias": alias},
        )
        created_codes.append(alias)

    # Traverse page by page using cursor with limit=3
    seen_codes = []
    cursor = None
    page_count = 0

    while True:
        url = f"/api/v1/links/feed?limit=3&q={tag}"
        if cursor:
            url += f"&cursor={cursor}"

        res = await verified_user.client.get(url)
        assert res.status_code == 200
        data = res.json()

        assert "items" in data
        assert "next_cursor" in data

        items = data["items"]
        for it in items:
            seen_codes.append(it["code"])

        cursor = data["next_cursor"]
        page_count += 1

        if cursor is None:
            break

    # We created 7 items, traversed with limit=3 -> 3 pages (3 + 3 + 1 items)
    assert page_count == 3
    assert len(seen_codes) == total_to_create
    # Ensure all created codes were seen and no duplicates
    assert set(seen_codes) == set(created_codes)
    assert len(seen_codes) == len(set(seen_codes))


async def test_cursor_pagination_invalid_cursor_returns_400(
    verified_user: AuthUserContext,
):
    """Malformed or invalid cursor returns 400 Bad Request."""
    res = await verified_user.client.get(
        "/api/v1/links/feed?cursor=not-a-valid-cursor-token!!!"
    )
    assert res.status_code == 400
    data = res.json()
    assert data["code"] == "BAD_REQUEST"
    assert "cursor" in data["message"].lower()


async def test_pagination_ownership_isolation(
    verified_user: AuthUserContext, unverified_user: AuthUserContext
):
    """Neither offset nor cursor endpoint leaks links from other users."""
    tag = uuid.uuid4().hex[:6]
    alias = f"private_{tag}"

    await verified_user.client.post(
        "/api/v1/links",
        headers=verified_user.cookie_headers,
        json={"url": "https://secret.company.internal", "alias": alias},
    )

    # Other user checks offset endpoint
    other_offset = (await unverified_user.client.get(f"/api/v1/links?q={tag}")).json()
    assert other_offset["total"] == 0
    assert len(other_offset["items"]) == 0

    # Other user checks cursor feed endpoint
    other_feed = (
        await unverified_user.client.get(f"/api/v1/links/feed?q={tag}")
    ).json()
    assert len(other_feed["items"]) == 0
    assert other_feed["next_cursor"] is None
