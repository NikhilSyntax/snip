import logging
import time
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.openapi.utils import get_openapi
from scalar_fastapi import get_scalar_api_reference

from app.core.config import settings
from app.core.db import engine
from app.core.errors import install_error_handlers
from app.core.olly import (
    reset_request_id,
    set_request_id,
    setup_olly,
    shutdown_olly,
)
from app.core.redis import close_redis
from app.modules.auth.router import router as auth_router
from app.modules.links.router import (
    redirect_router,
)
from app.modules.links.router import (
    router as links_router,
)
from app.modules.webhooks.router import router as webhooks_router

# Create a logger for this module.
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    yield
    await close_redis()
    await engine.dispose()
    shutdown_olly()


# Create the FastAPI application.
app = FastAPI(
    title=settings.app_name,
    lifespan=lifespan,
)

# Configure OpenTelemetry tracing, metrics, auto-instrumentation, and JSON logging.
setup_olly("snip-api", app=app, sync_engine=engine.sync_engine)

# Install unified error format handlers.
install_error_handlers(app)


@app.middleware("http")
async def request_id_logging_middleware(request: Request, call_next):
    """Attach a request_id to logs and response headers for tracing across workers."""
    req_id = request.headers.get("X-Request-ID") or f"req_{uuid.uuid4().hex[:12]}"
    token = set_request_id(req_id)
    start = time.monotonic()
    try:
        response = await call_next(request)
        duration_ms = round((time.monotonic() - start) * 1000, 2)
        response.headers["X-Request-ID"] = req_id
        logger.debug(
            "%s %s -> %s (%.2fms)",
            request.method,
            request.url.path,
            response.status_code,
            duration_ms,
        )
        return response
    finally:
        reset_request_id(token)


# -----------------------------------------
# OPENAPI & SCALAR SECURITY SCHEMES
# -----------------------------------------


def custom_openapi() -> dict:
    """Declare cookie and API-key auth schemes in OpenAPI / Scalar docs."""
    if app.openapi_schema:
        return app.openapi_schema

    schema = get_openapi(
        title=f"{settings.app_name} API",
        version="1.0.0",
        description="Snip URL Shortener and Identity API Documentation",
        routes=app.routes,
    )

    schema["components"] = schema.get("components", {})
    schema["components"]["securitySchemes"] = {
        "CookieAuth": {
            "type": "apiKey",
            "in": "cookie",
            "name": "snip_session",
            "description": "Stateful session cookie authentication",
        },
        "ApiKeyAuth": {
            "type": "apiKey",
            "in": "header",
            "name": "X-API-Key",
            "description": (
                "API key authentication via X-API-Key or Authorization: Bearer header"
            ),
        },
    }
    schema["security"] = [{"CookieAuth": []}, {"ApiKeyAuth": []}]

    app.openapi_schema = schema
    return app.openapi_schema


app.openapi = custom_openapi


# -----------------------------------------
# 1. REGISTER API ROUTERS
# -----------------------------------------

# Authentication endpoints (/api/v1/auth)
app.include_router(auth_router)

# Links API endpoints (/api/v1/links)
app.include_router(links_router)

# Webhooks API endpoints (/api/v1/webhooks)
app.include_router(webhooks_router)


# -----------------------------------------
# 2. HEALTH CHECK ENDPOINT
# -----------------------------------------


@app.get("/health")
def health_check():
    return {
        "status": "healthy",
        "service": "snip-api",
    }


# -----------------------------------------
# 3. SCALAR API DOCUMENTATION
# -----------------------------------------


@app.get("/docs/scalar", include_in_schema=False)
def scalar_docs():
    return get_scalar_api_reference(
        openapi_url=app.openapi_url,
        title=f"{settings.app_name} API Documentation",
    )


# -----------------------------------------
# 4. PUBLIC REDIRECT ROUTER (Mounted LAST)
# -----------------------------------------

# Public short URL redirect (/{code}) - MUST BE LAST so it doesn't swallow routes
app.include_router(redirect_router)
