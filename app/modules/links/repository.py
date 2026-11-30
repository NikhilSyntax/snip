from datetime import UTC, datetime

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.links.models import Link


def _build_link_filters(
    owner_id: int,
    q: str | None = None,
    expired: bool | None = None,
) -> list:
    """Build shared filter clauses for links queries."""
    filters = [Link.owner_id == owner_id]

    if q:
        escaped_q = q.replace("%", r"\%").replace("_", r"\_")
        pattern = f"%{escaped_q}%"
        filters.append(
            or_(
                Link.code.ilike(pattern),
                Link.target_url.ilike(pattern),
            )
        )

    if expired is not None:
        now = datetime.now(UTC)
        if expired:
            filters.append(Link.expires_at.is_not(None) & (Link.expires_at < now))
        else:
            filters.append(Link.expires_at.is_(None) | (Link.expires_at >= now))

    return filters


def _get_sort_order(sort: str):
    """
    Map allowed sort strings to SQLAlchemy order_by clauses.
    Always includes Link.id as a tie-breaker.
    """
    if sort == "created_at":
        return (Link.created_at.asc(), Link.id.asc())
    elif sort == "-created_at":
        return (Link.created_at.desc(), Link.id.desc())
    elif sort == "code":
        return (Link.code.asc(), Link.id.asc())
    elif sort == "-code":
        return (Link.code.desc(), Link.id.desc())
    return (Link.created_at.desc(), Link.id.desc())


async def get_link_by_code(
    session: AsyncSession,
    code: str,
) -> Link | None:
    """Find any link by its short code (used for public redirection)."""
    result = await session.execute(select(Link).where(Link.code == code))
    return result.scalar_one_or_none()


async def get_user_link_by_code(
    session: AsyncSession,
    code: str,
    owner_id: int,
) -> Link | None:
    """Find a link by code belonging specifically to the owner."""
    result = await session.execute(
        select(Link).where(
            Link.code == code,
            Link.owner_id == owner_id,
        )
    )
    return result.scalar_one_or_none()


async def list_links_by_owner(
    session: AsyncSession,
    owner_id: int,
) -> list[Link]:
    """Retrieve all links owned by a user in reverse chronological order."""
    result = await session.execute(
        select(Link)
        .where(Link.owner_id == owner_id)
        .order_by(Link.created_at.desc(), Link.id.desc())
    )
    return list(result.scalars().all())


async def count_links_by_owner(
    session: AsyncSession,
    owner_id: int,
    q: str | None = None,
    expired: bool | None = None,
) -> int:
    """Count the total number of links matching filter conditions."""
    filters = _build_link_filters(owner_id, q=q, expired=expired)
    stmt = select(func.count()).select_from(Link).where(*filters)
    result = await session.execute(stmt)
    return result.scalar_one() or 0


async def list_links_by_owner_paginated(
    session: AsyncSession,
    owner_id: int,
    page: int,
    size: int,
    sort: str = "-created_at",
    q: str | None = None,
    expired: bool | None = None,
) -> list[Link]:
    """Fetch an offset slice of links matching filter and sort criteria."""
    filters = _build_link_filters(owner_id, q=q, expired=expired)
    order_criteria = _get_sort_order(sort)
    offset_val = (page - 1) * size

    stmt = (
        select(Link)
        .where(*filters)
        .order_by(*order_criteria)
        .offset(offset_val)
        .limit(size)
    )
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def list_links_by_owner_feed(
    session: AsyncSession,
    owner_id: int,
    limit: int,
    cursor_tuple: tuple[datetime, int] | None = None,
    q: str | None = None,
    expired: bool | None = None,
) -> list[Link]:
    """
    Keyset query for cursor pagination.
    Fetches limit + 1 items ordered by (created_at DESC, id DESC).
    """
    filters = _build_link_filters(owner_id, q=q, expired=expired)

    if cursor_tuple is not None:
        cursor_dt, cursor_id = cursor_tuple
        keyset_filter = (Link.created_at < cursor_dt) | (
            (Link.created_at == cursor_dt) & (Link.id < cursor_id)
        )
        filters.append(keyset_filter)

    stmt = (
        select(Link)
        .where(*filters)
        .order_by(Link.created_at.desc(), Link.id.desc())
        .limit(limit + 1)
    )
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def create_link(
    session: AsyncSession,
    code: str,
    target_url: str,
    owner_id: int,
    expires_at: datetime | None = None,
) -> Link:
    """Insert and persist a new link record."""
    link = Link(
        code=code,
        target_url=target_url,
        owner_id=owner_id,
        expires_at=expires_at,
    )
    session.add(link)
    await session.commit()
    await session.refresh(link)
    return link


async def delete_link(
    session: AsyncSession,
    link: Link,
) -> None:
    """Delete a link row."""
    await session.delete(link)
    await session.commit()
