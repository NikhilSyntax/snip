import uuid
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app.core.config import settings
from app.core.security import hash_password, verify_password
from app.core.worker import process_one_batch
from app.main import app
from app.modules.auth.worker import EMAILS_QUEUE, handle_email_job

pytestmark = pytest.mark.anyio


@pytest.fixture
def mock_send_email():
    with patch("app.modules.auth.worker.send_email", new_callable=AsyncMock) as mock:
        yield mock


async def test_password_argon2():
    password = "MySecurePassword123!"
    hashed = hash_password(password)
    assert hashed.startswith("$argon2")
    assert verify_password(password, hashed) is True
    assert verify_password("WrongPassword!", hashed) is False


async def test_signup_and_verify_email(mock_send_email):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        email = f"user_{uuid.uuid4().hex[:8]}@example.com"
        password = "SuperPassword123!"

        # 1. Signup
        res = await client.post(
            "/api/v1/auth/signup",
            json={"email": email, "password": password},
        )
        assert res.status_code == 201
        assert "check your email" in res.json()["message"]

        # Verify email job was queued and delivered by auth worker
        await process_one_batch(EMAILS_QUEUE, handle_email_job, batch_size=100)
        assert mock_send_email.called
        matching_calls = [
            c.kwargs
            for c in mock_send_email.call_args_list
            if c.kwargs.get("recipient") == email
        ]
        assert len(matching_calls) == 1
        call_args = matching_calls[0]
        assert "Verify your Snip email address" in call_args["subject"]
        body = call_args["body"]
        assert f"{settings.base_url}/api/v1/auth/verify-email?token=" in body

        # Extract token from the email body
        import re

        match = re.search(r"verify-email\?token=([a-zA-Z0-9_\-]+)", body)
        assert match is not None
        token = match.group(1)

        # 2. Verify via GET link (simulating clicking in Mailpit / browser)
        verify_res = await client.get(f"/api/v1/auth/verify-email?token={token}")
        assert verify_res.status_code == 200
        assert "Email verified successfully" in verify_res.json()["message"]

        # 3. Verify that re-using token fails
        reused_res = await client.get(f"/api/v1/auth/verify-email?token={token}")
        assert reused_res.status_code == 400


async def test_login_and_cookie_attributes():
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        email = f"user_{uuid.uuid4().hex[:8]}@example.com"
        password = "SuperPassword123!"

        await client.post(
            "/api/v1/auth/signup",
            json={"email": email, "password": password},
        )

        # Bad login
        bad_login = await client.post(
            "/api/v1/auth/login",
            json={"email": email, "password": "WrongPassword!"},
        )
        assert bad_login.status_code == 401
        assert bad_login.json()["detail"] == "Invalid email or password."

        # Non-existent user login returns identical error (no email revelation)
        non_existent = await client.post(
            "/api/v1/auth/login",
            json={"email": "nonexistent@example.com", "password": "WrongPassword!"},
        )
        assert non_existent.status_code == 401
        assert non_existent.json()["detail"] == "Invalid email or password."

        # Successful login
        login_res = await client.post(
            "/api/v1/auth/login",
            json={"email": email, "password": password},
        )
        assert login_res.status_code == 200
        csrf_token = login_res.json()["csrf_token"]
        assert len(csrf_token) > 0

        # Cookie checks: HttpOnly, SameSite=lax, and Secure according to base_url
        assert "snip_session" in login_res.cookies
        cookie_header = login_res.headers.get("set-cookie", "")
        assert "httponly" in cookie_header.lower()
        assert "samesite=lax" in cookie_header.lower()
        if settings.base_url.startswith("https://"):
            assert "secure" in cookie_header.lower()


async def test_logout_and_logout_everywhere():
    transport = httpx.ASGITransport(app=app)
    email = f"user_{uuid.uuid4().hex[:8]}@example.com"
    password = "SuperPassword123!"

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        await client.post(
            "/api/v1/auth/signup",
            json={"email": email, "password": password},
        )

    # Login session 1
    async with httpx.AsyncClient(
        transport=transport, base_url="http://test"
    ) as session1:
        res1 = await session1.post(
            "/api/v1/auth/login",
            json={"email": email, "password": password},
        )
        csrf1 = res1.json()["csrf_token"]

        # Verify session 1 works
        me1 = await session1.get("/api/v1/auth/me")
        assert me1.status_code == 200
        assert me1.json()["email"] == email

        # Logout without CSRF token fails with 403
        fail_logout = await session1.post("/api/v1/auth/logout")
        assert fail_logout.status_code == 403

        # Logout session 1 with valid CSRF
        logout_res = await session1.post(
            "/api/v1/auth/logout",
            headers={"X-CSRF-Token": csrf1},
        )
        assert logout_res.status_code == 200

        # Session 1 immediately invalid
        me_after = await session1.get("/api/v1/auth/me")
        assert me_after.status_code == 401

    # Login two sessions for logout everywhere test
    async with (
        httpx.AsyncClient(transport=transport, base_url="http://test") as client_a,
        httpx.AsyncClient(transport=transport, base_url="http://test") as client_b,
    ):
        login_a = await client_a.post(
            "/api/v1/auth/login",
            json={"email": email, "password": password},
        )
        csrf_a = login_a.json()["csrf_token"]

        await client_b.post(
            "/api/v1/auth/login",
            json={"email": email, "password": password},
        )

        assert (await client_a.get("/api/v1/auth/me")).status_code == 200
        assert (await client_b.get("/api/v1/auth/me")).status_code == 200

        # Logout everywhere from client_a
        logout_all_res = await client_a.post(
            "/api/v1/auth/logout-everywhere",
            headers={"X-CSRF-Token": csrf_a},
        )
        assert logout_all_res.status_code == 200

        # Both sessions immediately terminated
        assert (await client_a.get("/api/v1/auth/me")).status_code == 401
        assert (await client_b.get("/api/v1/auth/me")).status_code == 401


async def test_forgot_and_reset_password(mock_send_email):
    import re

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        email = f"user_{uuid.uuid4().hex[:8]}@example.com"
        old_password = "OldPassword123!"
        new_password = "NewPassword456!"

        await client.post(
            "/api/v1/auth/signup",
            json={"email": email, "password": old_password},
        )

        # 1. Forgot password for non-existent email returns same generic message
        res_unknown = await client.post(
            "/api/v1/auth/forgot-password",
            json={"email": "nobody_exists@example.com"},
        )
        assert res_unknown.status_code == 200
        assert "If an account with that email exists" in res_unknown.json()["message"]

        # 2. Forgot password for real user returns same message
        res_real = await client.post(
            "/api/v1/auth/forgot-password",
            json={"email": email},
        )
        assert res_real.status_code == 200
        assert "If an account with that email exists" in res_real.json()["message"]

        # Drain email queue via auth worker and verify reset email was delivered
        await process_one_batch(EMAILS_QUEUE, handle_email_job, batch_size=100)
        assert mock_send_email.called
        reset_calls = [
            c.kwargs
            for c in mock_send_email.call_args_list
            if c.kwargs.get("recipient") == email
            and "Reset your Snip password" in c.kwargs.get("subject", "")
        ]
        assert len(reset_calls) == 1
        body = reset_calls[0]["body"]
        assert f"{settings.base_url}/api/v1/auth/reset-password?token=" in body

        match = re.search(r"reset-password\?token=([a-zA-Z0-9_\-]+)", body)
        assert match is not None
        reset_token = match.group(1)

        # 3. GET link check
        get_res = await client.get(f"/api/v1/auth/reset-password?token={reset_token}")
        assert get_res.status_code == 200
        assert "Reset token received" in get_res.json()["message"]

        # 4. Reset password via POST
        reset_res = await client.post(
            "/api/v1/auth/reset-password",
            json={"token": reset_token, "new_password": new_password},
        )
        assert reset_res.status_code == 200
        assert "Password reset successfully" in reset_res.json()["message"]

        # 5. Old password no longer works
        old_login = await client.post(
            "/api/v1/auth/login",
            json={"email": email, "password": old_password},
        )
        assert old_login.status_code == 401

        # 6. New password works
        new_login = await client.post(
            "/api/v1/auth/login",
            json={"email": email, "password": new_password},
        )
        assert new_login.status_code == 200


async def test_api_keys_and_dual_auth():
    transport = httpx.ASGITransport(app=app)
    email = f"user_{uuid.uuid4().hex[:8]}@example.com"
    password = "SecurePassword123!"

    async with httpx.AsyncClient(
        transport=transport, base_url="http://test"
    ) as user_client:
        await user_client.post(
            "/api/v1/auth/signup",
            json={"email": email, "password": password},
        )

        login_res = await user_client.post(
            "/api/v1/auth/login",
            json={"email": email, "password": password},
        )
        csrf_token = login_res.json()["csrf_token"]

        # 1. Create API Key without CSRF should fail with 403
        fail_create = await user_client.post(
            "/api/v1/auth/api-keys",
            json={"name": "CLI Key"},
        )
        assert fail_create.status_code == 403

        # 2. Create API Key with CSRF succeeds
        create_res = await user_client.post(
            "/api/v1/auth/api-keys",
            headers={"X-CSRF-Token": csrf_token},
            json={"name": "CLI Key", "expires_in_days": 30},
        )
        assert create_res.status_code == 201
        key_data = create_res.json()
        api_key_id = key_data["id"]
        raw_api_key = key_data["key"]
        assert raw_api_key.startswith("snip_")

        # 3. List API keys (works via cookie)
        list_res = await user_client.get("/api/v1/auth/api-keys")
        assert list_res.status_code == 200
        keys = list_res.json()
        assert any(k["id"] == api_key_id for k in keys)
        # Check that raw key or key_hash is never exposed
        assert "key" not in keys[0]
        assert "key_hash" not in keys[0]

        # 4. Use API key for authentication via Authorization: Bearer
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test"
        ) as api_client:
            me_bearer = await api_client.get(
                "/api/v1/auth/me",
                headers={"Authorization": f"Bearer {raw_api_key}"},
            )
            assert me_bearer.status_code == 200
            assert me_bearer.json()["email"] == email

            # 5. Use API key for authentication via X-API-Key
            me_x_header = await api_client.get(
                "/api/v1/auth/me",
                headers={"X-API-Key": raw_api_key},
            )
            assert me_x_header.status_code == 200
            assert me_x_header.json()["email"] == email

            # 6. API key can perform write without CSRF token
            second_key = await api_client.post(
                "/api/v1/auth/api-keys",
                headers={"Authorization": f"Bearer {raw_api_key}"},
                json={"name": "Second Key"},
            )
            assert second_key.status_code == 201

        # 7. Revoke API key
        revoke_res = await user_client.delete(
            f"/api/v1/auth/api-keys/{api_key_id}",
            headers={"X-CSRF-Token": csrf_token},
        )
        assert revoke_res.status_code == 200

        # 8. Revoked API key is immediately rejected
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test"
        ) as api_client:
            revoked_me = await api_client.get(
                "/api/v1/auth/me",
                headers={"Authorization": f"Bearer {raw_api_key}"},
            )
            assert revoked_me.status_code == 401
            assert "revoked" in revoked_me.json()["detail"].lower()


async def test_session_management():
    transport = httpx.ASGITransport(app=app)
    email = f"user_{uuid.uuid4().hex[:8]}@example.com"
    password = "SuperPassword123!"

    async with httpx.AsyncClient(
        transport=transport, base_url="http://test"
    ) as client1:
        await client1.post(
            "/api/v1/auth/signup",
            json={"email": email, "password": password},
        )

        login1 = await client1.post(
            "/api/v1/auth/login",
            json={"email": email, "password": password},
        )
        csrf1 = login1.json()["csrf_token"]
        assert "snip_session" in client1.cookies

        # Create session 2
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test"
        ) as client2:
            await client2.post(
                "/api/v1/auth/login",
                json={"email": email, "password": password},
            )
            session2_token = client2.cookies["snip_session"]

            # List active sessions via client1
            sessions_res = await client1.get("/api/v1/auth/sessions")
            assert sessions_res.status_code == 200
            sessions_list = sessions_res.json()
            assert len(sessions_list) >= 2

            # Identify session 2 id by hashing cookie token
            from sqlalchemy import select

            from app.core.db import SessionFactory
            from app.core.security import hash_token
            from app.modules.auth.models import Session as AuthSession

            async with SessionFactory() as db_session:
                s2_record = (
                    await db_session.execute(
                        select(AuthSession).where(
                            AuthSession.token_hash == hash_token(session2_token)
                        )
                    )
                ).scalar_one()
                session2_id = s2_record.id

            # Revoke session 2 from client 1
            del_res = await client1.delete(
                f"/api/v1/auth/sessions/{session2_id}",
                headers={"X-CSRF-Token": csrf1},
            )
            assert del_res.status_code == 200

            # Session 2 is now immediately logged out
            assert (await client2.get("/api/v1/auth/me")).status_code == 401
            # Session 1 is still active
            assert (await client1.get("/api/v1/auth/me")).status_code == 200


async def test_openapi_scalar_declares_auth_methods():
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        res = await client.get("/openapi.json")
        assert res.status_code == 200
        schema = res.json()
        assert "securitySchemes" in schema["components"]
        assert "CookieAuth" in schema["components"]["securitySchemes"]
        assert "ApiKeyAuth" in schema["components"]["securitySchemes"]
