from collections.abc import AsyncIterator

from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase

from app.core.config import settings

# ---------------------------------------------------------
# 1. DATABASE ENGINE
# ---------------------------------------------------------

engine = create_async_engine(
    settings.database_url,
    echo=False,
    pool_pre_ping=True,
)


# ---------------------------------------------------------
# 2. SESSION FACTORY
# ---------------------------------------------------------

SessionFactory = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


# ---------------------------------------------------------
# 3. BASE MODEL
# ---------------------------------------------------------


class Base(DeclarativeBase):
    pass


# ---------------------------------------------------------
# 4. FASTAPI DATABASE DEPENDENCY
# ---------------------------------------------------------


async def get_session() -> AsyncIterator[AsyncSession]:

    async with SessionFactory() as session:
        yield session
