import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.queue import enqueue
from app.core.security import (
    generate_token,
    hash_password,
    hash_token,
    verify_password,
)
from app.modules.auth.models import (
    APIKey,
    EmailToken,
)
from app.modules.auth.models import (
    Session as AuthSession,
)
from app.modules.auth.repository import create_user, get_user_by_email
from app.modules.auth.schemas import (
    ForgotPasswordResponse,
    LoginRequest,
    LoginResponse,
    ResetPasswordResponse,
    SignupRequest,
    SignupResponse,
)
from app.modules.users.models import User

logger = logging.getLogger(__name__)


# ==================================================
# CUSTOM EXCEPTIONS
# ==================================================


class EmailAlreadyRegisteredError(Exception):
    """Raised when someone tries to register an existing email."""


class InvalidCredentialsError(Exception):
    """Raised when the email or password is incorrect."""


class InvalidEmailTokenError(Exception):
    """Raised when a verification or reset token is invalid, expired, or used."""


class APIKeyNotFoundError(Exception):
    """Raised when an API key is not found for revocation."""


class SessionNotFoundError(Exception):
    """Raised when a session is not found for revocation."""


# ==================================================
# 1. SIGNUP
# ==================================================


async def signup(
    session: AsyncSession,
    data: SignupRequest,
) -> SignupResponse:
    """
    Register a new user and send an email verification token with a working link.
    """

    # 1. Normalize the email address.
    email = str(data.email).strip().lower()

    # 2. Check whether this email is already registered.
    existing_user = await get_user_by_email(session, email)

    if existing_user:
        raise EmailAlreadyRegisteredError("An account with this email already exists.")

    # 3. Hash the password. Never store the original password.
    password_hash = hash_password(data.password)

    # 4. Save the new user in the database.
    user = await create_user(
        session=session,
        email=email,
        password_hash=password_hash,
    )

    # 5. Generate a secure random verification token.
    raw_token = generate_token()

    # 6. Store only the token's SHA-256 hash in the database.
    email_token = EmailToken(
        user_id=user.id,
        token_hash=hash_token(raw_token),
        purpose="verify_email",
        expires_at=datetime.now(UTC) + timedelta(hours=24),
    )

    session.add(email_token)
    await session.commit()

    # 7. Construct a working link for Mailpit/browser.
    verification_link = (
        f"{settings.base_url}/api/v1/auth/verify-email?token={raw_token}"
    )

    # 8. Enqueue email job in the same DB transaction (outbox pattern).
    await enqueue(
        session,
        "emails",
        {
            "recipient": email,
            "subject": "Verify your Snip email address",
            "body": (
                f"Hello!\n\n"
                f"Welcome to Snip.\n\n"
                f"Please verify your email address by clicking the link below:\n\n"
                f"{verification_link}\n\n"
                f"Alternatively, your verification token is:\n\n"
                f"{raw_token}\n\n"
                f"This link and token expire in 24 hours.\n"
                f"If you did not create this account, ignore this email."
            ),
        },
        commit=False,
    )
    await session.commit()
    logger.info("User signed up user_id=%s", user.id)

    # 9. Return a safe response. Never return the raw token.
    return SignupResponse(
        message="Account created. Please check your email to verify your account."
    )


# ==================================================
# 2. LOGIN
# ==================================================


async def login(
    session: AsyncSession,
    data: LoginRequest,
) -> tuple[LoginResponse, str]:
    """
    Authenticate a user and create a new server-side session.

    Returns:
        LoginResponse: Safe response containing the CSRF token.
        str: Raw session token for the HttpOnly cookie.
    """

    # 1. Normalize the email address.
    email = str(data.email).strip().lower()

    # 2. Find the user by email.
    user = await get_user_by_email(session, email)

    # 3. Same error for unknown email & wrong password (never reveals email existence).
    if user is None or not verify_password(data.password, user.password_hash):
        logger.warning("Failed login attempt")
        raise InvalidCredentialsError("Invalid email or password.")

    # 4. Generate two separate random tokens.
    raw_session_token = generate_token()
    raw_csrf_token = generate_token()

    # 5. Create a new database session.
    # Only token hashes are stored in the database.
    new_session = AuthSession(
        user_id=user.id,
        token_hash=hash_token(raw_session_token),
        csrf_token_hash=hash_token(raw_csrf_token),
        expires_at=datetime.now(UTC) + timedelta(days=30),
    )

    # 6. Save the session.
    session.add(new_session)
    await session.commit()
    logger.info("User logged in user_id=%s session_id=%s", user.id, new_session.id)

    # 7. Return the CSRF token separately from the session token.
    response = LoginResponse(
        message="Login successful.",
        csrf_token=raw_csrf_token,
    )

    return response, raw_session_token


# ==================================================
# 3. EMAIL VERIFICATION
# ==================================================


async def verify_email(
    session: AsyncSession,
    token: str,
) -> None:
    """
    Verify a user's email using the token sent to their inbox.
    """

    # 1. Hash the token received from the user.
    token_hash = hash_token(token)

    # 2. Find the matching verification token.
    result = await session.execute(
        select(EmailToken).where(
            EmailToken.token_hash == token_hash,
            EmailToken.purpose == "verify_email",
        )
    )

    email_token = result.scalar_one_or_none()

    # 3. Reject unknown or previously used tokens.
    if email_token is None or email_token.used_at is not None:
        raise InvalidEmailTokenError("Invalid or already used verification token.")

    # 4. Reject expired tokens.
    now = datetime.now(UTC)

    if email_token.expires_at <= now:
        raise InvalidEmailTokenError("Verification token has expired.")

    # 5. Find the user associated with this token.
    user = await session.get(User, email_token.user_id)

    if user is None:
        raise InvalidEmailTokenError("Associated user does not exist.")

    # 6. Mark the user's email as verified.
    if user.email_verified_at is None:
        user.email_verified_at = now

    # 7. Mark the token as used to prevent replay.
    email_token.used_at = now

    # 8. Save both changes.
    await session.commit()
    logger.info("User email verified user_id=%s", user.id)


# ==================================================
# 4. FORGOT PASSWORD
# ==================================================


async def forgot_password(
    session: AsyncSession,
    email_input: str,
) -> ForgotPasswordResponse:
    """
    Handle forgot-password request.
    Never reveals whether an email is registered or not!
    """
    email = str(email_input).strip().lower()
    user = await get_user_by_email(session, email)

    generic_message = (
        "If an account with that email exists, a password reset link has been sent."
    )

    if user is None:
        # Return generic message without sending email
        return ForgotPasswordResponse(message=generic_message)

    # Invalidate existing unused password reset tokens for this user
    existing_tokens_result = await session.execute(
        select(EmailToken).where(
            EmailToken.user_id == user.id,
            EmailToken.purpose == "reset_password",
            EmailToken.used_at.is_(None),
        )
    )
    for old_token in existing_tokens_result.scalars():
        old_token.used_at = datetime.now(UTC)

    # Generate new secure random token
    raw_token = generate_token()
    now = datetime.now(UTC)

    email_token = EmailToken(
        user_id=user.id,
        token_hash=hash_token(raw_token),
        purpose="reset_password",
        expires_at=now + timedelta(hours=1),
    )
    session.add(email_token)

    # Construct working reset link for Mailpit/browser
    reset_link = f"{settings.base_url}/api/v1/auth/reset-password?token={raw_token}"

    await enqueue(
        session,
        "emails",
        {
            "recipient": email,
            "subject": "Reset your Snip password",
            "body": (
                "Hello,\n\n"
                "We received a request to reset the password for your Snip account."
                "\n\n"
                f"You can reset your password by clicking the link below:\n\n"
                f"{reset_link}\n\n"
                f"Alternatively, you can manually use this reset token:\n\n"
                f"{raw_token}\n\n"
                f"This link and token expire in 1 hour.\n"
                f"If you did not request this, you can safely ignore this email."
            ),
        },
        commit=False,
    )
    await session.commit()

    return ForgotPasswordResponse(message=generic_message)


# ==================================================
# 5. RESET PASSWORD
# ==================================================


async def reset_password(
    session: AsyncSession,
    token: str,
    new_password: str,
) -> ResetPasswordResponse:
    """
    Reset user's password using the provided token.
    Uses Argon2, marks token used, and invalidates all existing sessions.
    """
    token_hash = hash_token(token)

    result = await session.execute(
        select(EmailToken).where(
            EmailToken.token_hash == token_hash,
            EmailToken.purpose == "reset_password",
        )
    )
    email_token = result.scalar_one_or_none()

    if email_token is None or email_token.used_at is not None:
        raise InvalidEmailTokenError("Invalid or already used reset token.")

    now = datetime.now(UTC)
    if email_token.expires_at <= now:
        raise InvalidEmailTokenError("Password reset token has expired.")

    user = await session.get(User, email_token.user_id)
    if user is None:
        raise InvalidEmailTokenError("Associated user does not exist.")

    # Update password using Argon2
    user.password_hash = hash_password(new_password)
    email_token.used_at = now

    # Invalidate all active sessions for this user (log out everywhere)
    await session.execute(delete(AuthSession).where(AuthSession.user_id == user.id))

    await session.commit()
    logger.info("User password reset completed user_id=%s", user.id)

    return ResetPasswordResponse(
        message=(
            "Password reset successfully. You can now log in with your new password."
        )
    )


# ==================================================
# 6. LOGOUT EVERYWHERE
# ==================================================


async def logout_everywhere(
    session: AsyncSession,
    user_id: int,
) -> None:
    """
    Immediately delete all active sessions for the user.
    """
    await session.execute(delete(AuthSession).where(AuthSession.user_id == user_id))
    await session.commit()
    logger.info("User logged out everywhere user_id=%s", user_id)


async def list_sessions(
    session: AsyncSession,
    user_id: int,
) -> list[AuthSession]:
    """List all active sessions belonging to a user."""
    now = datetime.now(UTC)
    result = await session.execute(
        select(AuthSession)
        .where(
            AuthSession.user_id == user_id,
            AuthSession.expires_at > now,
            AuthSession.last_seen_at > now - timedelta(days=7),
        )
        .order_by(AuthSession.last_seen_at.desc())
    )
    return list(result.scalars().all())


async def revoke_session(
    session: AsyncSession,
    user_id: int,
    session_id: int,
) -> None:
    """Log out a single specific session belonging to the user."""
    result = await session.execute(
        select(AuthSession).where(
            AuthSession.id == session_id,
            AuthSession.user_id == user_id,
        )
    )
    target_session = result.scalar_one_or_none()

    if target_session is None:
        raise SessionNotFoundError("Session not found.")

    await session.delete(target_session)
    await session.commit()


# ==================================================
# 7. API KEYS MANAGEMENT
# ==================================================


async def create_api_key(
    session: AsyncSession,
    user_id: int,
    name: str,
    expires_in_days: int | None = None,
) -> tuple[APIKey, str]:
    """
    Generate and save a new API key.
    Returns (api_key_model, raw_key). The raw key is shown only once.
    """
    raw_secret = generate_token()
    raw_key = f"snip_{raw_secret}"
    prefix = raw_key[:12]
    key_hash = hash_token(raw_key)

    expires_at = None
    if expires_in_days is not None:
        expires_at = datetime.now(UTC) + timedelta(days=expires_in_days)

    api_key = APIKey(
        user_id=user_id,
        name=name.strip(),
        prefix=prefix,
        key_hash=key_hash,
        expires_at=expires_at,
    )
    session.add(api_key)
    await session.commit()
    await session.refresh(api_key)
    logger.info(
        "API key created key_id=%s user_id=%s prefix=%s",
        api_key.id,
        user_id,
        prefix,
    )

    return api_key, raw_key


async def list_api_keys(
    session: AsyncSession,
    user_id: int,
) -> list[APIKey]:
    """List all API keys belonging to a user."""
    result = await session.execute(
        select(APIKey)
        .where(APIKey.user_id == user_id)
        .order_by(APIKey.created_at.desc())
    )
    return list(result.scalars().all())


async def revoke_api_key(
    session: AsyncSession,
    user_id: int,
    key_id: int,
) -> None:
    """Revoke an API key immediately."""
    result = await session.execute(
        select(APIKey).where(
            APIKey.id == key_id,
            APIKey.user_id == user_id,
        )
    )
    api_key = result.scalar_one_or_none()

    if api_key is None:
        raise APIKeyNotFoundError("API key not found.")

    if api_key.revoked_at is None:
        api_key.revoked_at = datetime.now(UTC)
        await session.commit()
        logger.info("API key revoked key_id=%s user_id=%s", key_id, user_id)


# ==================================================
# 8. PERIODIC AUTH CLEANUP
# ==================================================


async def cleanup_expired_auth_records(
    session: AsyncSession,
    *,
    now: datetime | None = None,
) -> tuple[int, int]:
    """
    Delete expired/idle sessions and used/expired email tokens.
    Returns (deleted_sessions_count, deleted_tokens_count).
    """
    current_time = now or datetime.now(UTC)
    idle_cutoff = current_time - timedelta(days=7)

    del_sessions = await session.execute(
        delete(AuthSession).where(
            (AuthSession.expires_at <= current_time)
            | (AuthSession.last_seen_at <= idle_cutoff)
        )
    )
    del_tokens = await session.execute(
        delete(EmailToken).where(
            EmailToken.used_at.is_not(None) | (EmailToken.expires_at <= current_time)
        )
    )
    return del_sessions.rowcount or 0, del_tokens.rowcount or 0
