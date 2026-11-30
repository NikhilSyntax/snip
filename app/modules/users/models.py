from datetime import datetime

from sqlalchemy import DateTime, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base


class User(Base):
    """
    Represents a registered Snip user.

    One user can own multiple shortened links.
    """

    __tablename__ = "users"

    # Primary key: uniquely identifies each user.
    id: Mapped[int] = mapped_column(primary_key=True)

    # Email must be unique so two accounts cannot share an email.
    email: Mapped[str] = mapped_column(
        String(255),
        unique=True,
        index=True,
        nullable=False,
    )

    # Never store the original password. Store its secure hash.
    password_hash: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
    )

    # NULL means the user has not verified their email yet.
    email_verified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    # Database automatically sets the creation timestamp.
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )

    # Database automatically sets this when the row is inserted.
    # We'll handle updating it when a user changes their details.
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )
