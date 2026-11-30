from datetime import datetime

from sqlalchemy import (
    DateTime,
    ForeignKey,
    String,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base

# ==================================================
# 1. SESSIONS
# ==================================================


class Session(Base):
    __tablename__ = "sessions"

    # Unique ID for each session.
    id: Mapped[int] = mapped_column(primary_key=True)

    # Which user owns this session?
    # If the user is deleted, their sessions are deleted too.
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )

    # SHA-256 hash of the random session token.
    # Never store the actual session token.
    token_hash: Mapped[str] = mapped_column(
        String(64),
        unique=True,
        nullable=False,
    )

    # SHA-256 hash of the CSRF token for this session.
    # The raw CSRF token is never stored in the database.
    csrf_token_hash: Mapped[str | None] = mapped_column(
        String(64),
        nullable=True,
    )

    # Optional information about the device/browser.
    device: Mapped[str | None] = mapped_column(
        String(255),
        nullable=True,
    )

    ip_address: Mapped[str | None] = mapped_column(
        String(45),
        nullable=True,
    )

    # When was this session last active?
    # Used to enforce the 7-day idle timeout.
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )

    # When does this session expire absolutely?
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )


# ==================================================
# 2. API KEYS
# ==================================================


class APIKey(Base):
    __tablename__ = "api_keys"

    id: Mapped[int] = mapped_column(primary_key=True)

    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )

    # User-friendly name, e.g. "My Python script".
    name: Mapped[str] = mapped_column(
        String(100),
        nullable=False,
    )

    # SHA-256 hash of the actual API key.
    key_hash: Mapped[str] = mapped_column(
        String(64),
        unique=True,
        nullable=False,
    )

    # A short, non-secret identifier shown in the dashboard.
    # This helps users recognize which key they are looking at.
    prefix: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
    )

    # Updated when the key is successfully used.
    last_used_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    # Optional expiry. A key can also be revoked manually.
    expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    revoked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )


# ==================================================
# 3. EMAIL TOKENS
# ==================================================


class EmailToken(Base):
    __tablename__ = "email_tokens"

    id: Mapped[int] = mapped_column(primary_key=True)

    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )

    # SHA-256 hash of the random email token.
    token_hash: Mapped[str] = mapped_column(
        String(64),
        unique=True,
        nullable=False,
    )

    # Identifies what the token is allowed to do:
    # "verify_email" or "reset_password".
    purpose: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
    )

    # Token validity deadline.
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
    )

    # Set when the token is used.
    # A non-null value means it cannot be used again.
    used_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
