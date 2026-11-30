from datetime import datetime

from pydantic import BaseModel, EmailStr, Field


class SignupRequest(BaseModel):
    """
    Data required when someone creates a Snip account.
    """

    email: EmailStr

    # Minimum 10 characters; maximum 128.
    password: str = Field(min_length=10, max_length=128)


class SignupResponse(BaseModel):
    """
    Response returned after successful signup.
    """

    message: str


class LoginRequest(BaseModel):
    """
    Data required when someone logs into Snip.
    """

    email: EmailStr
    password: str = Field(min_length=1, max_length=128)


class LoginResponse(BaseModel):
    """
    Response returned after successful login.
    """

    message: str
    csrf_token: str


class VerifyEmailRequest(BaseModel):
    token: str = Field(min_length=32, max_length=128)


class VerifyEmailResponse(BaseModel):
    message: str


class ForgotPasswordRequest(BaseModel):
    email: EmailStr


class ForgotPasswordResponse(BaseModel):
    message: str


class ResetPasswordRequest(BaseModel):
    token: str = Field(min_length=32, max_length=128)
    new_password: str = Field(min_length=8, max_length=128)


class ResetPasswordResponse(BaseModel):
    message: str


class APIKeyCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    expires_in_days: int | None = Field(default=None, ge=1, le=365)


class APIKeyCreateResponse(BaseModel):
    id: int
    name: str
    prefix: str
    key: str
    created_at: datetime
    expires_at: datetime | None


class APIKeyResponse(BaseModel):
    id: int
    name: str
    prefix: str
    last_used_at: datetime | None
    created_at: datetime
    expires_at: datetime | None
    revoked_at: datetime | None


class SessionResponse(BaseModel):
    id: int
    device: str | None
    ip_address: str | None
    last_seen_at: datetime
    expires_at: datetime
    created_at: datetime


class GenericMessageResponse(BaseModel):
    message: str
