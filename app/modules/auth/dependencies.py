import secrets
from datetime import UTC, datetime, timedelta

from fastapi import Cookie, Depends, Header, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_session
from app.core.security import hash_token
from app.modules.auth.models import APIKey
from app.modules.auth.models import Session as AuthSession
from app.modules.users.models import User


def extract_api_key(
    authorization: str | None = None,
    x_api_key: str | None = None,
) -> str | None:
    """Extract raw API key from Authorization header or X-API-Key header."""
    if x_api_key and x_api_key.strip():
        return x_api_key.strip()

    if authorization and authorization.strip():
        parts = authorization.strip().split(maxsplit=1)
        if len(parts) == 2 and parts[0].lower() in {"bearer", "token", "apikey"}:
            return parts[1].strip()
        if len(parts) == 1 and not parts[0].lower().startswith("bearer"):
            return parts[0].strip()

    return None


async def authenticate_via_api_key(
    raw_key: str,
    session: AsyncSession,
) -> User:
    """Validate API key and return associated user."""
    key_hash = hash_token(raw_key)

    result = await session.execute(select(APIKey).where(APIKey.key_hash == key_hash))
    api_key = result.scalar_one_or_none()

    if api_key is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid API key.",
        )

    if api_key.revoked_at is not None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="API key has been revoked.",
        )

    now = datetime.now(UTC)
    if api_key.expires_at is not None and api_key.expires_at <= now:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="API key has expired.",
        )

    # Update last_used_at timestamp
    api_key.last_used_at = now
    await session.commit()

    user = await session.get(User, api_key.user_id)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User no longer exists.",
        )

    return user


async def authenticate_via_session(
    session_token: str,
    session: AsyncSession,
) -> tuple[User, AuthSession]:
    """Validate session cookie and return user and session model."""
    token_hash = hash_token(session_token)

    result = await session.execute(
        select(AuthSession).where(AuthSession.token_hash == token_hash)
    )
    auth_session = result.scalar_one_or_none()

    if auth_session is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid session.",
        )

    now = datetime.now(UTC)

    # Check 30-day absolute expiration
    if auth_session.expires_at <= now:
        await session.delete(auth_session)
        await session.commit()
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session expired.",
        )

    # Check 7-day inactivity expiration
    if auth_session.last_seen_at <= now - timedelta(days=7):
        await session.delete(auth_session)
        await session.commit()
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session expired due to inactivity.",
        )

    # Refresh last_seen_at at most once every 5 minutes
    if auth_session.last_seen_at <= now - timedelta(minutes=5):
        auth_session.last_seen_at = now
        await session.commit()

    user = await session.get(User, auth_session.user_id)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User no longer exists.",
        )

    return user, auth_session


async def get_current_user(
    authorization: str | None = Header(default=None, alias="Authorization"),
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
    session_token: str | None = Cookie(default=None, alias="snip_session"),
    session: AsyncSession = Depends(get_session),
) -> User:
    """
    Identify the current user accepting either a session cookie or an API key.
    Tries session cookie first, then falls back to API key.
    """
    if session_token:
        user, _ = await authenticate_via_session(session_token, session)
        return user

    raw_api_key = extract_api_key(authorization, x_api_key)
    if raw_api_key:
        return await authenticate_via_api_key(raw_api_key, session)

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Not authenticated.",
    )


async def require_verified(
    current_user: User = Depends(get_current_user),
) -> User:
    """Ensure the authenticated user has verified their email address."""
    if current_user.email_verified_at is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Email address must be verified.",
        )
    return current_user


async def require_csrf_token(
    csrf_token: str | None = Header(default=None, alias="X-CSRF-Token"),
    session_token: str | None = Cookie(default=None, alias="snip_session"),
    session: AsyncSession = Depends(get_session),
) -> AuthSession:
    """
    Validate the CSRF token belonging to the current session.
    """
    if not session_token or not csrf_token:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Missing session or CSRF token.",
        )

    _, auth_session = await authenticate_via_session(session_token, session)

    if auth_session.csrf_token_hash is None or not secrets.compare_digest(
        hash_token(csrf_token),
        auth_session.csrf_token_hash,
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid CSRF token.",
        )

    return auth_session


async def get_current_user_write(
    authorization: str | None = Header(default=None, alias="Authorization"),
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
    csrf_token: str | None = Header(default=None, alias="X-CSRF-Token"),
    session_token: str | None = Cookie(default=None, alias="snip_session"),
    session: AsyncSession = Depends(get_session),
) -> User:
    """
    Authenticate for state-changing (write) requests:
    - If authenticating with a session cookie: CSRF token is required and verified.
    - If authenticating with an API key: CSRF is not required.
    """
    if session_token:
        if not csrf_token:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Missing CSRF token for cookie-authenticated write.",
            )

        user, auth_session = await authenticate_via_session(session_token, session)

        if auth_session.csrf_token_hash is None or not secrets.compare_digest(
            hash_token(csrf_token),
            auth_session.csrf_token_hash,
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Invalid CSRF token.",
            )

        return user

    raw_api_key = extract_api_key(authorization, x_api_key)
    if raw_api_key:
        return await authenticate_via_api_key(raw_api_key, session)

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Not authenticated.",
    )


async def require_verified_write(
    current_user: User = Depends(get_current_user_write),
) -> User:
    """Ensure the user has verified their email address for write operations."""
    if current_user.email_verified_at is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Email address must be verified.",
        )
    return current_user
