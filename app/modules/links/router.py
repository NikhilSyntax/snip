from datetime import UTC, datetime
from typing import Literal

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    Query,
    Request,
    Response,
    status,
)
from fastapi.responses import RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_session
from app.core.pagination import CursorPage, Page
from app.modules.analytics import get_stats
from app.modules.links.dependencies import (
    api_limit,
    api_limit_write,
    create_limit,
    redirect_limit,
)
from app.modules.links.schemas import (
    DailyClickOut,
    LinkCreate,
    LinkOut,
    LinkStatsOut,
    LinkUpdate,
)
from app.modules.links.service import (
    create_link,
    delete_link,
    enqueue_click_event,
    get_link,
    list_user_links_feed,
    list_user_links_paginated,
    resolve_redirect_target,
    update_link,
)

# ==================================================
# 1. AUTHENTICATED LINKS API ROUTER
# ==================================================

router = APIRouter(
    prefix="/api/v1/links",
    tags=["Links"],
)


@router.post(
    "",
    response_model=LinkOut,
    status_code=status.HTTP_201_CREATED,
)
async def create_link_endpoint(
    data: LinkCreate,
    current_user=Depends(create_limit),
    session: AsyncSession = Depends(get_session),
) -> LinkOut:
    """
    Create a new shortened link.
    Requires verified email and valid CSRF token if cookie-authenticated.
    """
    return await create_link(
        session=session,
        owner_id=current_user.id,
        data=data,
    )


@router.get(
    "",
    response_model=Page[LinkOut],
    status_code=status.HTTP_200_OK,
)
async def list_links_endpoint(
    page: int = Query(default=1, ge=1, description="Page number (1-indexed)"),
    size: int = Query(default=20, ge=1, le=100, description="Items per page (max 100)"),
    sort: Literal["created_at", "-created_at", "code", "-code"] = Query(
        default="-created_at",
        description="Sort field: created_at, -created_at, code, -code",
    ),
    q: str | None = Query(
        default=None,
        max_length=100,
        description="Case-insensitive search in short code or target URL",
    ),
    expired: bool | None = Query(
        default=None,
        description="Filter by expiration: true = expired only, false = active only",
    ),
    current_user=Depends(api_limit),
    session: AsyncSession = Depends(get_session),
) -> Page[LinkOut]:
    """
    List links owned by the current user using server-side offset pagination.
    Supports filtering by search query (q) and expiration status (expired),
    and sorting with deterministic tie-breaking.
    """
    return await list_user_links_paginated(
        session=session,
        owner_id=current_user.id,
        page=page,
        size=size,
        sort=sort,
        q=q,
        expired=expired,
    )


@router.get(
    "/feed",
    response_model=CursorPage[LinkOut],
    status_code=status.HTTP_200_OK,
)
async def list_links_feed_endpoint(
    cursor: str | None = Query(
        default=None,
        description="Opaque base64 cursor token from previous page",
    ),
    limit: int = Query(
        default=20,
        ge=1,
        le=100,
        description="Number of items to fetch (max 100)",
    ),
    q: str | None = Query(
        default=None,
        max_length=100,
        description="Case-insensitive search query",
    ),
    expired: bool | None = Query(
        default=None,
        description="Filter by expiration: true = expired only, false = active only",
    ),
    current_user=Depends(api_limit),
    session: AsyncSession = Depends(get_session),
) -> CursorPage[LinkOut]:
    """
    List links owned by the current user using cursor (keyset) pagination.
    Fast at any depth and safe against item shifting during concurrent inserts.
    """
    return await list_user_links_feed(
        session=session,
        owner_id=current_user.id,
        limit=limit,
        cursor=cursor,
        q=q,
        expired=expired,
    )


@router.get(
    "/{code}",
    response_model=LinkOut,
    status_code=status.HTTP_200_OK,
)
async def get_link_endpoint(
    code: str,
    current_user=Depends(api_limit),
    session: AsyncSession = Depends(get_session),
) -> LinkOut:
    """
    Get metadata for a single link.
    Returns 404 if not found or owned by another user.
    """
    return await get_link(
        session=session,
        code=code,
        owner_id=current_user.id,
    )


@router.get(
    "/{code}/stats",
    response_model=LinkStatsOut,
    status_code=status.HTTP_200_OK,
)
async def get_link_stats_endpoint(
    code: str,
    current_user=Depends(api_limit),
    session: AsyncSession = Depends(get_session),
) -> LinkStatsOut:
    """
    Get click analytics (total clicks, last click, 7-day trend) for a link.
    Returns 404 if not found or owned by another user.
    """
    link = await get_link(
        session=session,
        code=code,
        owner_id=current_user.id,
    )
    stats = await get_stats(session, link_id=link.id)
    return LinkStatsOut(
        code=link.code,
        total_clicks=stats.total_clicks,
        last_clicked_at=stats.last_clicked_at,
        clicks_by_day=[
            DailyClickOut(date=day.date, clicks=day.clicks)
            for day in stats.clicks_by_day
        ],
    )


@router.patch(
    "/{code}",
    response_model=LinkOut,
    status_code=status.HTTP_200_OK,
)
async def update_link_endpoint(
    code: str,
    data: LinkUpdate,
    current_user=Depends(api_limit_write),
    session: AsyncSession = Depends(get_session),
) -> LinkOut:
    """
    Update target URL or expiration of an existing link.
    Returns 404 if not found or owned by another user.
    """
    return await update_link(
        session=session,
        code=code,
        owner_id=current_user.id,
        data=data,
    )


@router.delete(
    "/{code}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_link_endpoint(
    code: str,
    response: Response,
    current_user=Depends(api_limit_write),
    session: AsyncSession = Depends(get_session),
) -> Response:
    """
    Delete a link.
    Returns 404 if not found or owned by another user.
    """
    await delete_link(
        session=session,
        code=code,
        owner_id=current_user.id,
    )
    return Response(
        status_code=status.HTTP_204_NO_CONTENT,
        headers=dict(response.headers),
    )


# ==================================================
# 2. PUBLIC REDIRECT ROUTER (Must be mounted last)
# ==================================================

redirect_router = APIRouter(
    tags=["Redirect"],
)


@redirect_router.get(
    "/{code}",
    status_code=status.HTTP_302_FOUND,
    response_class=RedirectResponse,
)
async def redirect_endpoint(
    code: str,
    request: Request,
    response: Response,
    background_tasks: BackgroundTasks,
    _: None = Depends(redirect_limit),
    session: AsyncSession = Depends(get_session),
) -> RedirectResponse:
    """
    Public short URL redirection.
    Enqueues a click telemetry job as a background task after resolving.
    Returns 302 Found with Location header on success.
    Returns 410 Gone if expired.
    Returns 404 Not Found if non-existent.
    """
    resolved = await resolve_redirect_target(session=session, code=code)
    from app.core.olly import get_request_id, inject_context

    background_tasks.add_task(
        enqueue_click_event,
        link_id=resolved.link_id,
        owner_id=resolved.owner_id,
        code=code,
        clicked_at=datetime.now(UTC),
        referrer=request.headers.get("referer"),
        user_agent=request.headers.get("user-agent"),
        request_id=get_request_id(),
        trace_context=inject_context(),
    )
    return RedirectResponse(
        url=resolved.target_url,
        status_code=status.HTTP_302_FOUND,
        headers=dict(response.headers),
    )
