from fastapi import Depends, Request, Response

from app.core.rate_limit import enforce_rate_limit, get_client_ip
from app.modules.auth import (
    get_current_user,
    get_current_user_write,
    require_verified_write,
)

CREATE_LINK_LIMIT = 30
CREATE_LINK_WINDOW = 60  # 30 / minute

API_LIMIT = 120
API_WINDOW = 60  # 120 / minute

REDIRECT_LIMIT = 300
REDIRECT_WINDOW = 60  # 300 / minute


async def create_limit(
    response: Response,
    current_user=Depends(require_verified_write),
):
    """Rate limit link creation to 30 requests/minute per authenticated user."""
    await enforce_rate_limit(
        key=f"links:create:user:{current_user.id}",
        limit=CREATE_LINK_LIMIT,
        window=CREATE_LINK_WINDOW,
        response=response,
        fail_open=True,
    )
    return current_user


async def api_limit(
    response: Response,
    current_user=Depends(get_current_user),
):
    """Rate limit read link API calls to 120 requests/minute per user."""
    await enforce_rate_limit(
        key=f"links:api:user:{current_user.id}",
        limit=API_LIMIT,
        window=API_WINDOW,
        response=response,
        fail_open=True,
    )
    return current_user


async def api_limit_write(
    response: Response,
    current_user=Depends(get_current_user_write),
):
    """Rate limit write link API calls (update/delete) to 120 req/min per user."""
    await enforce_rate_limit(
        key=f"links:api:user:{current_user.id}",
        limit=API_LIMIT,
        window=API_WINDOW,
        response=response,
        fail_open=True,
    )
    return current_user


async def redirect_limit(
    request: Request,
    response: Response,
) -> None:
    """Rate limit public redirects to 300 requests/minute per client IP."""
    client_ip = get_client_ip(request)
    await enforce_rate_limit(
        key=f"links:redirect:ip:{client_ip}",
        limit=REDIRECT_LIMIT,
        window=REDIRECT_WINDOW,
        response=response,
        fail_open=True,
    )
