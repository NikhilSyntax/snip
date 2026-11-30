# syntax=docker/dockerfile:1

FROM python:3.12-slim-bookworm

# Install uv from Astral's official image
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

WORKDIR /app

# Enable bytecode compilation and copy mode for Docker layers
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_NO_DEV=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:$PATH"

# 1. Layer-cached dependency install from lockfile (no dev dependencies)
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-install-project --no-dev

# 2. Copy application code & migrations
COPY README.md alembic.ini ./
COPY app ./app
COPY migrations ./migrations

# 3. Sync project environment without dev deps
RUN uv sync --locked --no-dev

# Run as a non-root user
RUN useradd --create-home --shell /bin/bash appuser && \
    chown -R appuser:appuser /app
USER appuser

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
