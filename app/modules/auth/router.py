from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.db import get_session
from app.core.rate_limit import enforce_rate_limit, get_client_ip
from app.modules.auth.dependencies import (
    get_current_user,
    get_current_user_write,
    require_csrf_token,
)
from app.modules.auth.models import Session as AuthSession
from app.modules.auth.schemas import (
    APIKeyCreateRequest,
    APIKeyCreateResponse,
    APIKeyResponse,
    ForgotPasswordRequest,
    ForgotPasswordResponse,
    GenericMessageResponse,
    LoginRequest,
    LoginResponse,
    ResetPasswordRequest,
    ResetPasswordResponse,
    SessionResponse,
    SignupRequest,
    SignupResponse,
    VerifyEmailRequest,
    VerifyEmailResponse,
)
from app.modules.auth.service import (
    APIKeyNotFoundError,
    EmailAlreadyRegisteredError,
    InvalidCredentialsError,
    InvalidEmailTokenError,
    SessionNotFoundError,
    create_api_key,
    forgot_password,
    list_api_keys,
    list_sessions,
    login,
    logout_everywhere,
    reset_password,
    revoke_api_key,
    revoke_session,
    signup,
    verify_email,
)
from app.modules.users.models import User

# Create the authentication router.
router = APIRouter(
    prefix="/api/v1/auth",
    tags=["Authentication"],
)


# ==================================================
# 1. SIGNUP
# ==================================================


@router.post(
    "/signup",
    response_model=SignupResponse,
    status_code=status.HTTP_201_CREATED,
)
async def signup_endpoint(
    data: SignupRequest,
    request: Request,
    response: Response,
    session: AsyncSession = Depends(get_session),
) -> SignupResponse:
    """Register a new Snip user (rate limited: 5 / hour per IP)."""
    client_ip = get_client_ip(request)
    await enforce_rate_limit(
        key=f"auth:signup:ip:{client_ip}",
        limit=5,
        window=3600,
        response=response,
        fail_open=True,
    )

    try:
        return await signup(session, data)

    except EmailAlreadyRegisteredError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An account with this email already exists.",
            headers=dict(response.headers),
        ) from exc


# ==================================================
# 2. LOGIN
# ==================================================


@router.post(
    "/login",
    response_model=LoginResponse,
)
async def login_endpoint(
    data: LoginRequest,
    request: Request,
    response: Response,
    session: AsyncSession = Depends(get_session),
) -> LoginResponse:
    """Authenticate a user and create a session cookie (rate limited by IP & email)."""
    client_ip = get_client_ip(request)
    email_key = str(data.email).strip().lower()

    await enforce_rate_limit(
        key=f"auth:login:ip:{client_ip}",
        limit=30,
        window=900,
        response=response,
        fail_open=True,
    )
    await enforce_rate_limit(
        key=f"auth:login:email:{email_key}",
        limit=10,
        window=900,
        response=response,
        fail_open=True,
    )

    try:
        login_response, raw_session_token = await login(
            session=session,
            data=data,
        )

    except InvalidCredentialsError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password.",
            headers=dict(response.headers),
        ) from exc

    # Store the session token in an HttpOnly cookie.
    # JavaScript in the browser cannot directly read this cookie.
    response.set_cookie(
        key="snip_session",
        value=raw_session_token,
        httponly=True,
        secure=settings.base_url.startswith("https://"),
        samesite="lax",
        max_age=30 * 24 * 60 * 60,
        path="/",
    )

    return login_response


# ==================================================
# 3. CURRENT USER
# ==================================================


@router.get("/me")
async def get_me(
    current_user: User = Depends(get_current_user),
) -> dict[str, object]:
    """Return the currently logged-in user (supports Cookie or API key)."""

    return {
        "id": current_user.id,
        "email": current_user.email,
        "email_verified": current_user.email_verified_at is not None,
        "created_at": current_user.created_at,
    }


# ==================================================
# 4. LOGOUT (SINGLE SESSION)
# ==================================================


@router.post("/logout")
async def logout_endpoint(
    response: Response,
    auth_session: AuthSession = Depends(require_csrf_token),
    session: AsyncSession = Depends(get_session),
) -> dict[str, str]:
    """Delete the current session and clear the browser cookie."""

    # Delete the authenticated session from the database immediately.
    await session.delete(auth_session)
    await session.commit()

    # Tell the browser to remove its session cookie.
    response.delete_cookie(
        key="snip_session",
        path="/",
        httponly=True,
        samesite="lax",
        secure=settings.base_url.startswith("https://"),
    )

    return {"message": "Logout successful."}


# ==================================================
# 5. LOGOUT EVERYWHERE
# ==================================================


@router.post("/logout-everywhere")
async def logout_everywhere_endpoint(
    response: Response,
    current_user: User = Depends(get_current_user_write),
    session: AsyncSession = Depends(get_session),
) -> dict[str, str]:
    """Delete all active sessions for the user immediately and clear the cookie."""

    await logout_everywhere(session=session, user_id=current_user.id)

    response.delete_cookie(
        key="snip_session",
        path="/",
        httponly=True,
        samesite="lax",
        secure=settings.base_url.startswith("https://"),
    )

    return {"message": "Logged out everywhere successfully."}


# ==================================================
# 5b. SESSIONS MANAGEMENT
# ==================================================


@router.get(
    "/sessions",
    response_model=list[SessionResponse],
)
async def list_sessions_endpoint(
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> list[SessionResponse]:
    """List all active sessions belonging to the current user."""
    active_sessions = await list_sessions(session=session, user_id=current_user.id)
    return [
        SessionResponse(
            id=s.id,
            device=s.device,
            ip_address=s.ip_address,
            last_seen_at=s.last_seen_at,
            expires_at=s.expires_at,
            created_at=s.created_at,
        )
        for s in active_sessions
    ]


@router.delete(
    "/sessions/{session_id}",
    response_model=GenericMessageResponse,
)
async def revoke_session_endpoint(
    session_id: int,
    current_user: User = Depends(get_current_user_write),
    session: AsyncSession = Depends(get_session),
) -> GenericMessageResponse:
    """Log out a single specific session belonging to the user."""
    try:
        await revoke_session(
            session=session, user_id=current_user.id, session_id=session_id
        )
    except SessionNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Session not found.",
        ) from exc

    return GenericMessageResponse(message="Session revoked successfully.")


# ==================================================
# 6. EMAIL VERIFICATION
# ==================================================


@router.get(
    "/verify-email",
    response_model=VerifyEmailResponse,
)
async def verify_email_get_endpoint(
    token: str = Query(..., min_length=32, max_length=128),
    session: AsyncSession = Depends(get_session),
) -> VerifyEmailResponse:
    """Verify email via query parameter when clicking the link in Mailpit or browser."""

    try:
        await verify_email(session=session, token=token)
    except InvalidEmailTokenError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired verification token.",
        ) from exc

    return VerifyEmailResponse(message="Email verified successfully.")


@router.post(
    "/verify-email",
    response_model=VerifyEmailResponse,
)
async def verify_email_endpoint(
    data: VerifyEmailRequest,
    session: AsyncSession = Depends(get_session),
) -> VerifyEmailResponse:
    """Verify a user's email using JSON payload."""

    try:
        await verify_email(session=session, token=data.token)
    except InvalidEmailTokenError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired verification token.",
        ) from exc

    return VerifyEmailResponse(message="Email verified successfully.")


# ==================================================
# 7. FORGOT PASSWORD
# ==================================================


@router.post(
    "/forgot-password",
    response_model=ForgotPasswordResponse,
)
async def forgot_password_endpoint(
    data: ForgotPasswordRequest,
    response: Response,
    session: AsyncSession = Depends(get_session),
) -> ForgotPasswordResponse:
    """
    Request password reset email (rate limited: 3 / hour per email).
    Never reveals whether the email address is registered.
    """
    email_key = str(data.email).strip().lower()
    await enforce_rate_limit(
        key=f"auth:forgot:email:{email_key}",
        limit=3,
        window=3600,
        response=response,
        fail_open=True,
    )
    return await forgot_password(session=session, email_input=str(data.email))


# ==================================================
# 8. RESET PASSWORD
# ==================================================


@router.get("/reset-password")
async def reset_password_get_endpoint(
    token: str = Query(..., min_length=32, max_length=128),
) -> dict[str, str]:
    """Validate that reset link is structured properly."""
    return {
        "message": (
            "Reset token received. Please send a POST request with the new password."
        ),
        "token": token,
    }


@router.post(
    "/reset-password",
    response_model=ResetPasswordResponse,
)
async def reset_password_endpoint(
    data: ResetPasswordRequest,
    session: AsyncSession = Depends(get_session),
) -> ResetPasswordResponse:
    """Reset user password using token and log out of all active sessions."""

    try:
        return await reset_password(
            session=session,
            token=data.token,
            new_password=data.new_password,
        )
    except InvalidEmailTokenError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired reset token.",
        ) from exc


# ==================================================
# 9. API KEYS
# ==================================================


@router.post(
    "/api-keys",
    response_model=APIKeyCreateResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_api_key_endpoint(
    data: APIKeyCreateRequest,
    current_user: User = Depends(get_current_user_write),
    session: AsyncSession = Depends(get_session),
) -> APIKeyCreateResponse:
    """
    Create a new API key.
    The raw key is returned only once and must be stored securely by the caller.
    """
    api_key, raw_key = await create_api_key(
        session=session,
        user_id=current_user.id,
        name=data.name,
        expires_in_days=data.expires_in_days,
    )

    return APIKeyCreateResponse(
        id=api_key.id,
        name=api_key.name,
        prefix=api_key.prefix,
        key=raw_key,
        created_at=api_key.created_at,
        expires_at=api_key.expires_at,
    )


@router.get(
    "/api-keys",
    response_model=list[APIKeyResponse],
)
async def list_api_keys_endpoint(
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> list[APIKeyResponse]:
    """List all API keys for the current user (never reveals secret key or hash)."""
    keys = await list_api_keys(session=session, user_id=current_user.id)
    return [
        APIKeyResponse(
            id=k.id,
            name=k.name,
            prefix=k.prefix,
            last_used_at=k.last_used_at,
            created_at=k.created_at,
            expires_at=k.expires_at,
            revoked_at=k.revoked_at,
        )
        for k in keys
    ]


@router.delete(
    "/api-keys/{key_id}",
    response_model=GenericMessageResponse,
)
async def revoke_api_key_endpoint(
    key_id: int,
    current_user: User = Depends(get_current_user_write),
    session: AsyncSession = Depends(get_session),
) -> GenericMessageResponse:
    """Revoke an API key immediately."""
    try:
        await revoke_api_key(
            session=session,
            user_id=current_user.id,
            key_id=key_id,
        )
    except APIKeyNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="API key not found.",
        ) from exc

    return GenericMessageResponse(message="API key revoked successfully.")
