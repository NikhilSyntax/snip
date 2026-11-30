import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.db import SessionFactory
from app.core.errors import ConflictError, GoneError, NotFoundError
from app.core.olly import get_meter, get_request_id, get_tracer
from app.core.pagination import (
    CursorPage,
    Page,
    decode_cursor,
    encode_cursor,
)
from app.core.queue import enqueue
from app.modules.links.cache import (
    delete_cached_link,
    get_cached_link,
    set_cached_link,
    set_missing_link,
)
from app.modules.links.codes import generate_code
from app.modules.links.models import Link
from app.modules.links.repository import (
    count_links_by_owner,
    get_link_by_code,
    get_user_link_by_code,
    list_links_by_owner,
    list_links_by_owner_feed,
    list_links_by_owner_paginated,
)
from app.modules.links.repository import (
    create_link as repo_create_link,
)
from app.modules.links.repository import (
    delete_link as repo_delete_link,
)
from app.modules.links.schemas import LinkCreate, LinkOut, LinkUpdate


def format_link_out(link: Link) -> LinkOut:
    """Format a Link model into a LinkOut response schema with full short URL."""
    return LinkOut(
        id=link.id,
        code=link.code,
        target_url=link.target_url,
        short_url=f"{settings.base_url}/{link.code}",
        owner_id=link.owner_id,
        expires_at=link.expires_at,
        created_at=link.created_at,
        updated_at=link.updated_at,
    )


async def create_link(
    session: AsyncSession,
    owner_id: int,
    data: LinkCreate,
) -> LinkOut:
    """
    Create a new shortened link.
    - If custom alias given: checks uniqueness; raises 409 if taken.
    - If no alias: generates random code with up to 5 collision retries.
    """
    target_url = str(data.url)

    if data.alias:
        # Custom alias requested
        existing = await get_link_by_code(session, data.alias)
        if existing:
            raise ConflictError("Alias already taken.")
        code = data.alias
    else:
        # Auto-generate short code with collision retry
        code = None
        for _ in range(5):
            candidate = generate_code(7)
            existing = await get_link_by_code(session, candidate)
            if not existing:
                code = candidate
                break

        if code is None:
            logger.warning(
                "Exhausted short code collision retries for owner_id=%s", owner_id
            )
            raise ConflictError(
                "Could not generate a unique short code. Please try again."
            )

    link = await repo_create_link(
        session=session,
        code=code,
        target_url=target_url,
        owner_id=owner_id,
        expires_at=data.expires_at,
    )

    # Clear any stale negative-cache entry if a custom alias was previously probed
    if data.alias:
        await delete_cached_link(link.code)

    logger.info("Link created code=%s owner_id=%s", link.code, owner_id)
    return format_link_out(link)


async def get_link(
    session: AsyncSession,
    code: str,
    owner_id: int,
) -> LinkOut:
    """
    Fetch a single link by code for its owner.
    Returns 404 if not found or if owned by someone else (never 403).
    """
    link = await get_user_link_by_code(session, code=code, owner_id=owner_id)
    if not link:
        raise NotFoundError("Link not found.")

    return format_link_out(link)


async def list_user_links(
    session: AsyncSession,
    owner_id: int,
) -> list[LinkOut]:
    """List all links owned by the current user."""
    links = await list_links_by_owner(session, owner_id=owner_id)
    return [format_link_out(link) for link in links]


async def list_user_links_paginated(
    session: AsyncSession,
    owner_id: int,
    page: int = 1,
    size: int = 20,
    sort: str = "-created_at",
    q: str | None = None,
    expired: bool | None = None,
) -> Page[LinkOut]:
    """Retrieve links for the owner using offset-based pagination."""
    total = await count_links_by_owner(
        session=session,
        owner_id=owner_id,
        q=q,
        expired=expired,
    )
    raw_links = await list_links_by_owner_paginated(
        session=session,
        owner_id=owner_id,
        page=page,
        size=size,
        sort=sort,
        q=q,
        expired=expired,
    )
    items = [format_link_out(link) for link in raw_links]
    return Page.create(items=items, total=total, page=page, size=size)


async def list_user_links_feed(
    session: AsyncSession,
    owner_id: int,
    limit: int = 20,
    cursor: str | None = None,
    q: str | None = None,
    expired: bool | None = None,
) -> CursorPage[LinkOut]:
    """Retrieve links for the owner using keyset/cursor pagination."""
    cursor_tuple = decode_cursor(cursor)
    raw_links = await list_links_by_owner_feed(
        session=session,
        owner_id=owner_id,
        limit=limit,
        cursor_tuple=cursor_tuple,
        q=q,
        expired=expired,
    )

    has_next = len(raw_links) > limit
    page_links = raw_links[:limit] if has_next else raw_links

    items = [format_link_out(link) for link in page_links]

    next_cursor = None
    if has_next and page_links:
        last_link = page_links[-1]
        next_cursor = encode_cursor(last_link.created_at, last_link.id)

    return CursorPage(items=items, next_cursor=next_cursor)


async def update_link(
    session: AsyncSession,
    code: str,
    owner_id: int,
    data: LinkUpdate,
) -> LinkOut:
    """
    Update destination URL or expiration date.
    Returns 404 if not found or owned by someone else.
    """
    link = await get_user_link_by_code(session, code=code, owner_id=owner_id)
    if not link:
        raise NotFoundError("Link not found.")

    if data.url is not None:
        link.target_url = str(data.url)

    # Allow setting or updating expiration date
    if "expires_at" in data.model_fields_set:
        link.expires_at = data.expires_at

    await session.commit()
    await session.refresh(link)

    # Invalidate after DB commit so stale targets/expiries are never re-cached
    await delete_cached_link(link.code)

    logger.info("Link updated code=%s owner_id=%s", link.code, owner_id)
    return format_link_out(link)


async def delete_link(
    session: AsyncSession,
    code: str,
    owner_id: int,
) -> None:
    """
    Delete a link owned by the current user.
    Returns 404 if not found or owned by someone else.
    """
    link = await get_user_link_by_code(session, code=code, owner_id=owner_id)
    if not link:
        raise NotFoundError("Link not found.")

    await repo_delete_link(session, link)
    # Invalidate after DB commit
    await delete_cached_link(code)
    logger.info("Link deleted code=%s owner_id=%s", code, owner_id)


logger = logging.getLogger(__name__)
_tracer = get_tracer(__name__)
_meter = get_meter(__name__)
_cache_hits = _meter.create_counter(
    "snip.links.cache.hits",
    description="Redirect cache hits in Redis",
)
_cache_misses = _meter.create_counter(
    "snip.links.cache.misses",
    description="Redirect cache misses falling back to Postgres",
)


@dataclass(frozen=True)
class RedirectTarget:
    """Minimal link metadata needed to redirect and publish a click event."""

    link_id: int
    owner_id: int
    target_url: str


async def resolve_redirect_target(
    session: AsyncSession,
    code: str,
) -> RedirectTarget:
    """
    Resolve a short code for public redirection using cache-aside via Redis.
    Returns RedirectTarget on success.
    Raises:
        NotFoundError (404) if code does not exist.
        GoneError (410) if link has expired.
    """
    with _tracer.start_as_current_span(
        "links.resolve",
        attributes={"link.code": code},
    ) as span:
        now = datetime.now(UTC)

        # 1. Check Redis cache first (fails gracefully to DB if Redis is unavailable)
        cached = await get_cached_link(code)
        if cached is not None:
            if cached.missing:
                span.set_attribute("cache.hit", True)
                _cache_hits.add(1, {"missing": "true"})
                raise NotFoundError("Link not found.")
            if cached.expires_at is not None:
                exp = (
                    cached.expires_at
                    if cached.expires_at.tzinfo is not None
                    else cached.expires_at.replace(tzinfo=UTC)
                )
                if exp <= now:
                    span.set_attribute("cache.hit", True)
                    await delete_cached_link(code)
                    raise GoneError("Link has expired.")
            if (
                cached.target_url is not None
                and cached.id is not None
                and cached.owner_id is not None
            ):
                span.set_attribute("cache.hit", True)
                _cache_hits.add(1, {"missing": "false"})
                return RedirectTarget(
                    link_id=cached.id,
                    owner_id=cached.owner_id,
                    target_url=cached.target_url,
                )

        # 2. Cache miss (or Redis unavailable) -> query Postgres
        span.set_attribute("cache.hit", False)
        _cache_misses.add(1)
        link = await get_link_by_code(session, code)
        if not link:
            await set_missing_link(code)
            raise NotFoundError("Link not found.")

        if link.expires_at is not None and link.expires_at <= now:
            raise GoneError("Link has expired.")

        # 3. Populate cache for subsequent redirects
        await set_cached_link(link)

        return RedirectTarget(
            link_id=link.id,
            owner_id=link.owner_id,
            target_url=link.target_url,
        )


async def resolve_redirect(
    session: AsyncSession,
    code: str,
) -> str:
    """Return destination URL for a short code."""
    resolved = await resolve_redirect_target(session, code)
    return resolved.target_url


async def enqueue_click_event(
    *,
    link_id: int,
    owner_id: int,
    code: str | None = None,
    clicked_at: datetime,
    referrer: str | None = None,
    user_agent: str | None = None,
    request_id: str | None = None,
    trace_context: dict[str, str] | None = None,
) -> None:
    """
    Publish a click job into the Postgres `clicks` queue.
    Designed for FastAPI BackgroundTasks so it runs after the redirect response.
    """
    payload = {
        "event_id": uuid.uuid4().hex,
        "link_id": link_id,
        "owner_id": owner_id,
        "code": code,
        "clicked_at": clicked_at.isoformat(),
        "referrer": referrer,
        "user_agent": user_agent,
        "request_id": request_id or get_request_id(),
    }
    try:
        async with SessionFactory() as db_session:
            await enqueue(
                db_session,
                "clicks",
                payload,
                commit=True,
                trace_context=trace_context,
            )
    except Exception:
        logger.exception("Failed to enqueue click event for link_id=%s", link_id)
