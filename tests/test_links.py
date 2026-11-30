import subprocess
import sys
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from tests.conftest import AuthUserContext

pytestmark = pytest.mark.anyio


# ==================================================
# 1. CREATE LINK TESTS (POST /api/v1/links)
# ==================================================


async def test_create_link_unauthenticated(client: httpx.AsyncClient):
    """Anonymous request to create link fails with 401 and unified error shape."""
    res = await client.post(
        "/api/v1/links",
        json={"url": "https://example.com"},
    )
    assert res.status_code == 401
    data = res.json()
    assert data["code"] == "UNAUTHORIZED"
    assert "message" in data


async def test_create_link_unverified_email(unverified_user: AuthUserContext):
    """User with unverified email cannot create links (403 Forbidden)."""
    res = await unverified_user.client.post(
        "/api/v1/links",
        headers=unverified_user.cookie_headers,
        json={"url": "https://example.com"},
    )
    assert res.status_code == 403
    data = res.json()
    assert data["code"] == "FORBIDDEN"
    assert "verified" in data["message"].lower()


async def test_create_link_validation_errors(verified_user: AuthUserContext):
    """Invalid URLs or alias formats fail with 422 Unprocessable Entity."""
    # Invalid URL
    res_bad_url = await verified_user.client.post(
        "/api/v1/links",
        headers=verified_user.cookie_headers,
        json={"url": "not-a-valid-url"},
    )
    assert res_bad_url.status_code == 422
    assert res_bad_url.json()["code"] == "VALIDATION_ERROR"

    # Alias too short (< 3 chars)
    res_short = await verified_user.client.post(
        "/api/v1/links",
        headers=verified_user.cookie_headers,
        json={"url": "https://example.com", "alias": "ab"},
    )
    assert res_short.status_code == 422
    assert res_short.json()["code"] == "VALIDATION_ERROR"

    # Alias with illegal characters (spaces or symbols)
    res_illegal = await verified_user.client.post(
        "/api/v1/links",
        headers=verified_user.cookie_headers,
        json={"url": "https://example.com", "alias": "my alias!"},
    )
    assert res_illegal.status_code == 422
    assert res_illegal.json()["code"] == "VALIDATION_ERROR"


async def test_create_link_success_random_code(verified_user: AuthUserContext):
    """Creating link without alias generates a 7-character base62 code."""
    res = await verified_user.client.post(
        "/api/v1/links",
        headers=verified_user.cookie_headers,
        json={"url": "https://google.com/search?q=fastapi"},
    )
    assert res.status_code == 201
    data = res.json()
    assert len(data["code"]) == 7
    assert data["target_url"] == "https://google.com/search?q=fastapi"
    assert data["owner_id"] == verified_user.user.id
    assert f"/{data['code']}" in data["short_url"]


async def test_create_link_custom_alias_and_conflict(verified_user: AuthUserContext):
    """Custom alias succeeds, but duplicate alias fails with 409 Conflict."""
    alias = f"alias_{uuid.uuid4().hex[:8]}"

    # First creation succeeds
    res1 = await verified_user.client.post(
        "/api/v1/links",
        headers=verified_user.cookie_headers,
        json={"url": "https://fastapi.tiangolo.com", "alias": alias},
    )
    assert res1.status_code == 201
    assert res1.json()["code"] == alias

    # Second creation with same alias returns 409 Conflict
    res2 = await verified_user.client.post(
        "/api/v1/links",
        headers=verified_user.cookie_headers,
        json={"url": "https://other.com", "alias": alias},
    )
    assert res2.status_code == 409
    data = res2.json()
    assert data["code"] == "CONFLICT"
    assert "already taken" in data["message"].lower()


async def test_create_link_with_api_key(
    client: httpx.AsyncClient, verified_user: AuthUserContext
):
    """API key can create links without CSRF token."""
    res = await client.post(
        "/api/v1/links",
        headers=verified_user.api_key_headers,
        json={"url": "https://example.org/api-created"},
    )
    assert res.status_code == 201
    assert res.json()["owner_id"] == verified_user.user.id


# ==================================================
# 2. LIST & DETAIL TESTS (GET /api/v1/links)
# ==================================================


async def test_list_and_get_link_ownership(
    verified_user: AuthUserContext, unverified_user: AuthUserContext
):
    """Users only see their own links; other users' links return 404 (not 403)."""
    # verified_user creates a link
    created = (
        await verified_user.client.post(
            "/api/v1/links",
            headers=verified_user.cookie_headers,
            json={"url": "https://secret-dashboard.internal"},
        )
    ).json()
    code = created["code"]

    # verified_user lists their links
    my_page = (await verified_user.client.get("/api/v1/links")).json()
    assert any(link["code"] == code for link in my_page["items"])

    # verified_user gets details
    detail = await verified_user.client.get(f"/api/v1/links/{code}")
    assert detail.status_code == 200
    assert detail.json()["code"] == code

    # unverified_user lists links -> should NOT see verified_user's link
    other_page = (await unverified_user.client.get("/api/v1/links")).json()
    assert not any(link["code"] == code for link in other_page["items"])

    # unverified_user attempts to get verified_user's link -> 404 Not Found (NEVER 403)
    res_other = await unverified_user.client.get(f"/api/v1/links/{code}")
    assert res_other.status_code == 404
    assert res_other.json()["code"] == "NOT_FOUND"


# ==================================================
# 3. UPDATE & DELETE TESTS (PATCH & DELETE)
# ==================================================


async def test_update_and_delete_link(
    verified_user: AuthUserContext, unverified_user: AuthUserContext
):
    """Updating/deleting links enforces ownership and CSRF on cookie writes."""
    created = (
        await verified_user.client.post(
            "/api/v1/links",
            headers=verified_user.cookie_headers,
            json={"url": "https://initial-site.com"},
        )
    ).json()
    code = created["code"]

    # 1. Update without CSRF token fails with 403
    fail_update = await verified_user.client.patch(
        f"/api/v1/links/{code}",
        json={"url": "https://updated-site.com/docs"},
    )
    assert fail_update.status_code == 403

    # 2. Update with CSRF token succeeds
    res_update = await verified_user.client.patch(
        f"/api/v1/links/{code}",
        headers=verified_user.cookie_headers,
        json={"url": "https://updated-site.com/docs"},
    )
    assert res_update.status_code == 200
    assert res_update.json()["target_url"] == "https://updated-site.com/docs"

    # 3. Another user cannot update -> 404
    other_update = await unverified_user.client.patch(
        f"/api/v1/links/{code}",
        headers=unverified_user.cookie_headers,
        json={"url": "https://hacked-site.com"},
    )
    assert other_update.status_code == 404

    # 4. Another user cannot delete -> 404
    other_delete = await unverified_user.client.delete(
        f"/api/v1/links/{code}",
        headers=unverified_user.cookie_headers,
    )
    assert other_delete.status_code == 404

    # 5. Owner deletes link -> 204 No Content
    delete_res = await verified_user.client.delete(
        f"/api/v1/links/{code}",
        headers=verified_user.cookie_headers,
    )
    assert delete_res.status_code == 204

    # 6. Subsequent get returns 404
    assert (await verified_user.client.get(f"/api/v1/links/{code}")).status_code == 404


# ==================================================
# 4. PUBLIC REDIRECT TESTS (GET /{code})
# ==================================================


async def test_public_redirect_302_and_404(
    client: httpx.AsyncClient, verified_user: AuthUserContext
):
    """Public redirect returns 302 with Location header; non-existent returns 404."""
    # Create active link
    created = (
        await verified_user.client.post(
            "/api/v1/links",
            headers=verified_user.cookie_headers,
            json={"url": "https://example.com/target-page"},
        )
    ).json()
    code = created["code"]

    # Redirect GET request
    res = await client.get(f"/{code}", follow_redirects=False)
    assert res.status_code == 302
    assert res.headers["location"] == "https://example.com/target-page"

    # Non-existent code returns 404
    res_404 = await client.get("/nonExistentCode99", follow_redirects=False)
    assert res_404.status_code == 404
    assert res_404.json()["code"] == "NOT_FOUND"


async def test_public_redirect_410_gone(
    client: httpx.AsyncClient, verified_user: AuthUserContext
):
    """Expired link returns 410 Gone."""
    past_expiry = (datetime.now(UTC) - timedelta(hours=1)).isoformat()

    created = (
        await verified_user.client.post(
            "/api/v1/links",
            headers=verified_user.cookie_headers,
            json={"url": "https://expired-link.org", "expires_at": past_expiry},
        )
    ).json()
    code = created["code"]

    res = await client.get(f"/{code}", follow_redirects=False)
    assert res.status_code == 410
    data = res.json()
    assert data["code"] == "GONE"
    assert "expired" in data["message"].lower()


async def test_public_router_order_does_not_swallow_routes(client: httpx.AsyncClient):
    """Public /{code} route must not swallow /health or /docs/scalar."""
    res_health = await client.get("/health")
    assert res_health.status_code == 200
    assert res_health.json()["status"] == "healthy"

    res_scalar = await client.get("/docs/scalar")
    assert res_scalar.status_code == 200


# ==================================================
# 5. IMPORT-LINTER INTEGRATION TEST
# ==================================================


async def test_import_linter_passes():
    """Verify that import-linter contracts pass with zero violations."""
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from importlinter.cli import lint_imports; lint_imports()",
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, (
        f"Import linter failed:\n{result.stdout}\n{result.stderr}"
    )
    assert "0 broken" in result.stdout
    assert "KEPT" in result.stdout
