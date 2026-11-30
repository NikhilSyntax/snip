import asyncio
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from app.core.db import SessionFactory, engine
from app.core.redis import close_redis
from app.core.security import generate_token, hash_password, hash_token
from app.main import app
from app.modules.auth.models import APIKey
from app.modules.auth.models import Session as AuthSession
from app.modules.users.models import User

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def cleanup_db() -> Iterator[None]:
    yield

    async def _cleanup() -> None:
        await close_redis()
        await engine.dispose()

    asyncio.run(_cleanup())


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


class AuthUserContext:
    def __init__(
        self,
        user: User,
        client: httpx.AsyncClient,
        session_token: str,
        csrf_token: str,
        api_key: str,
    ):
        self.user = user
        self.client = client
        self.session_token = session_token
        self.csrf_token = csrf_token
        self.api_key = api_key

    @property
    def cookie_headers(self) -> dict[str, str]:
        return {"X-CSRF-Token": self.csrf_token}

    @property
    def api_key_headers(self) -> dict[str, str]:
        return {"X-API-Key": self.api_key}

    @property
    def bearer_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}"}


async def create_test_user(
    verified: bool = True,
    email: str | None = None,
    password: str = "TestPassword123!",
) -> tuple[User, str]:
    """Helper to insert a user directly into the database."""
    if email is None:
        email = f"user_{uuid.uuid4().hex[:8]}@example.com"

    now = datetime.now(UTC)
    async with SessionFactory() as db:
        user = User(
            email=email,
            password_hash=hash_password(password),
            email_verified_at=now if verified else None,
        )
        db.add(user)
        await db.commit()
        await db.refresh(user)

    return user, password


@pytest.fixture
async def verified_user() -> AsyncIterator[AuthUserContext]:
    """Create a verified logged-in user with active session, CSRF token, and API key."""
    user, _ = await create_test_user(verified=True)

    raw_session = generate_token()
    raw_csrf = generate_token()
    raw_api_key = f"snip_{generate_token()}"
    now = datetime.now(UTC)

    async with SessionFactory() as db:
        auth_session = AuthSession(
            user_id=user.id,
            token_hash=hash_token(raw_session),
            csrf_token_hash=hash_token(raw_csrf),
            expires_at=now + timedelta(days=30),
            last_seen_at=now,
        )
        db.add(auth_session)

        api_key = APIKey(
            user_id=user.id,
            name="Test Key",
            prefix=raw_api_key[:12],
            key_hash=hash_token(raw_api_key),
        )
        db.add(api_key)
        await db.commit()

    transport = httpx.ASGITransport(app=app)
    c = httpx.AsyncClient(
        transport=transport,
        base_url="http://test",
        cookies={"snip_session": raw_session},
    )

    yield AuthUserContext(
        user=user,
        client=c,
        session_token=raw_session,
        csrf_token=raw_csrf,
        api_key=raw_api_key,
    )

    await c.aclose()


@pytest.fixture
async def unverified_user() -> AsyncIterator[AuthUserContext]:
    """Create an unverified logged-in user with active session."""
    user, _ = await create_test_user(verified=False)

    raw_session = generate_token()
    raw_csrf = generate_token()
    raw_api_key = f"snip_{generate_token()}"
    now = datetime.now(UTC)

    async with SessionFactory() as db:
        auth_session = AuthSession(
            user_id=user.id,
            token_hash=hash_token(raw_session),
            csrf_token_hash=hash_token(raw_csrf),
            expires_at=now + timedelta(days=30),
            last_seen_at=now,
        )
        db.add(auth_session)

        api_key = APIKey(
            user_id=user.id,
            name="Unverified Key",
            prefix=raw_api_key[:12],
            key_hash=hash_token(raw_api_key),
        )
        db.add(api_key)
        await db.commit()

    transport = httpx.ASGITransport(app=app)
    c = httpx.AsyncClient(
        transport=transport,
        base_url="http://test",
        cookies={"snip_session": raw_session},
    )

    yield AuthUserContext(
        user=user,
        client=c,
        session_token=raw_session,
        csrf_token=raw_csrf,
        api_key=raw_api_key,
    )

    await c.aclose()
