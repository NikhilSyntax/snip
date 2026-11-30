## Summary

Describe what changed and why.

## Type of Change

- [ ] Feature
- [ ] Bug fix
- [ ] Refactor / chore
- [ ] Database migration (verify backwards compatibility with currently running code)

## Checklist

- [ ] `uv run ruff check .` passes
- [ ] `uv run ruff format --check .` passes
- [ ] `uv run lint-imports` passes (all architecture contracts kept)
- [ ] `uv run pytest -v` passes against Postgres and Redis
- [ ] Database migrations (`alembic upgrade head`) are backwards-compatible and tested
- [ ] No secrets, tokens, API keys, or `.env` files are included in the diff
