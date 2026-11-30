from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.users.models import User


async def get_user_by_email(
    session: AsyncSession,
    email: str,
) -> User | None:
    """
    Find a user using their email address.

    Returns:
        User object if found.
        None if no user exists with that email.
    """

    result = await session.execute(select(User).where(User.email == email))

    return result.scalar_one_or_none()


async def create_user(
    session: AsyncSession,
    email: str,
    password_hash: str,
) -> User:
    """
    Create and save a new user in PostgreSQL.
    """

    user = User(
        email=email,
        password_hash=password_hash,
    )

    # Tell SQLAlchemy that this object should be inserted.
    session.add(user)

    # Execute the INSERT and commit the transaction.
    await session.commit()

    # Fetch database-generated values, such as the user's ID.
    await session.refresh(user)

    return user
