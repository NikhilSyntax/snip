from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base


class Link(Base):
    """
    Represents a shortened URL.

    Each link belongs to one registered user.
    """

    __tablename__ = "links"

    # Primary key: uniquely identifies each link.
    id: Mapped[int] = mapped_column(primary_key=True)

    # Short code used in URLs, e.g. snip.com/aB12xYz or custom alias.
    # Every short code must be unique.
    code: Mapped[str] = mapped_column(
        String(32),
        unique=True,
        nullable=False,
    )

    # The original destination URL.
    target_url: Mapped[str] = mapped_column(
        String(2048),
        nullable=False,
    )

    # The user who owns this shortened link.
    # ForeignKey ensures that the owner exists in the users table.
    owner_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )

    # Optional expiration date. NULL means the link never expires.
    expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )

    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    # Helps retrieve a user's links in creation order efficiently.
    __table_args__ = (
        Index("ix_links_owner_created_id", "owner_id", "created_at", "id"),
    )
