# Snip

[![Snip CI](https://github.com/NikhilSyntax/snip/actions/workflows/ci.yml/badge.svg)](https://github.com/NikhilSyntax/snip/actions/workflows/ci.yml)
[![Snip Deploy](https://github.com/NikhilSyntax/snip/actions/workflows/deploy.yml/badge.svg)](https://github.com/NikhilSyntax/snip/actions/workflows/deploy.yml)

FastAPI + PostgreSQL URL shortener with stateful auth, API keys, Redis caching & rate limiting, OpenTelemetry observability, and Postgres-backed background queues (`pgmq`).

---

## Quick Start (Local Development)

1. Copy `.env.example` to `.env` and fill in database, Redis, and SMTP values (or use Docker Compose below):
   ```bash
   cp .env.example .env
   ```
2. Install dependencies and run migrations:
   ```bash
   uv sync --locked --all-groups
   uv run alembic upgrade head
   ```
3. Run the API and background workers (or boot everything with `docker compose up --build`):
   ```bash
   uv run uvicorn app.main:app --reload
   uv run python -m app.modules.analytics.worker
   uv run python -m app.modules.webhooks.worker
   uv run python -m app.modules.auth.worker
   ```
4. Verify lint, formatting, module boundaries, and tests:
   ```bash
   uv run ruff check .
   uv run ruff format --check .
   uv run lint-imports
   uv run pytest -v
   ```

---

## Architecture Notes: Choosing a Job Queue

Snip uses a small queue abstraction in [`app/core/queue.py`](app/core/queue.py) (`enqueue`, `claim`, `complete`, `retry_later`, `dead_letter`). Keeping modules behind that boundary allowed us to swap from a hand-built `jobs` table (Phase 9a) to `pgmq` (Phase 9b) without modifying module code.

### When to use which queue?

| Option | When to choose it |
| :--- | :--- |
| **DIY Postgres table (`SKIP LOCKED`)** | Best when you want zero extensions or third-party infrastructure (e.g., strict managed Postgres without `pgmq`), tiny operational surface, custom schema columns, or exact learning/control over visibility timeouts and dead-letter tables. |
| **`pgmq` (Postgres extension / SQL-only)** | Best default for Postgres-centric apps: keeps transactional outbox guarantees (enqueue in the same DB transaction as business writes) while avoiding maintaining custom `FOR UPDATE SKIP LOCKED`, archive/dead-letter, and metric SQL yourself. |
| **External broker (AWS SQS, RabbitMQ, Redis Streams/Celery)** | Choose when queue volume outgrows Postgres write/VACUUM capacity (tens of thousands of jobs/sec), when you need independent scaling/isolation between database and messaging, multi-region fan-out, or native serverless event triggers (e.g. SQS -> Lambda). |

---

## Verifying Webhook Signatures

Every webhook POST sent by Snip includes two signature headers:

- `X-Snip-Timestamp`: Unix epoch timestamp (seconds) when the delivery was signed.
- `X-Snip-Signature`: `sha256=<hex>` HMAC-SHA256 digest of `f"{timestamp}.{raw_body}"` computed with your subscription's `whsec_...` secret.

To protect against tampering and replay attacks:
1. Check that `abs(time.time() - int(timestamp)) <= 300` (reject requests older than 5 minutes).
2. Recompute `sha256=` + `HMAC-SHA256(secret, f"{timestamp}.{raw_body}")` using the exact raw request body bytes.
3. Compare using a constant-time comparison (`hmac.compare_digest`), never `==`.
4. Deduplicate deliveries by the payload's unique `id` (`evt_...`), as delivery is at-least-once.

```python
import hashlib
import hmac
import time


def verify_snip_signature(
    secret: str, timestamp: str, raw_body: bytes, signature: str
) -> bool:
    if abs(time.time() - int(timestamp)) > 300:
        return False
    signed_payload = f"{int(timestamp)}.{raw_body.decode('utf-8')}".encode("utf-8")
    expected = (
        "sha256="
        + hmac.new(secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()
    )
    return hmac.compare_digest(expected, signature)
```

See [`examples/webhook_receiver.py`](examples/webhook_receiver.py) for a complete runnable receiver.

---

## Docker & Separate Services

Snip packages one Docker image ([`Dockerfile`](Dockerfile)) and runs the API and each background worker as separate containers in [`docker-compose.yml`](docker-compose.yml):

```bash
# Start Postgres (pgmq), Redis, Mailpit, run migrations, API, and all 3 workers
docker compose up --build

# Scale analytics workers independently without touching the API
docker compose up -d --scale analytics-worker=3

# Gracefully stop a worker (finishes its in-flight job before exiting)
docker compose stop analytics-worker
```

### Modular Monolith vs. Microservices: When to Split

- **Keep a single codebase / multi-process containers** (Snip's default) when one team owns the system, modules benefit from shared database transactions (e.g., transactional outbox in `pgmq`), and independent horizontal scaling is all you need (`--scale analytics-worker=3`).
- **Split into truly separate HTTP services** only when a domain requires independent deployment lifecycles, different runtimes/languages, separate databases for scale or compliance, or dedicated team ownership — because splitting introduces network hops, timeouts, partial failures, and API versioning overhead.

---

## CI/CD & Production Deployment

### Pipelines

- **[`.github/workflows/ci.yml`](.github/workflows/ci.yml)** runs on every PR and push to `main`: starts real Postgres (`ghcr.io/pgmq/pg17-pgmq:latest`) and Redis (`redis:7-alpine`) service containers, then runs `ruff check`, `ruff format --check`, `lint-imports`, `alembic upgrade head`, `pytest`, and `docker build`.
- **[`.github/workflows/deploy.yml`](.github/workflows/deploy.yml)** runs on pushes to `main` (and manual `workflow_dispatch`): builds and pushes `ghcr.io/<owner>/snip:<commit-sha>` + `:latest`, runs `alembic upgrade head` against production Neon Postgres, triggers the host deploy hook(s) inside the GitHub `production` environment, and smoke-tests `/health`.

### Production Services Topology

All 4 processes run from the same GHCR image with different start commands:

| Service | Command |
| :--- | :--- |
| `api` | `uvicorn app.main:app --host 0.0.0.0 --port 8000` |
| `analytics-worker` | `python -m app.modules.analytics.worker` |
| `webhook-worker` | `python -m app.modules.webhooks.worker` |
| `email-worker` | `python -m app.modules.auth.worker` |

Required production environment variables on the host:
- `DATABASE_URL`: Neon **direct** Postgres URL using `postgresql+asyncpg://...` (with `?ssl=require` for asyncpg).
- `REDIS_URL`: Upstash TLS Redis URL (`rediss://default:<password>@<host>:<port>`).
- `BASE_URL`: Public HTTPS origin (e.g., `https://snip.example.com`) so session cookies set `Secure` and verification emails link publicly.
- `TRUSTED_PROXIES`: Comma-separated reverse-proxy IPs/CIDRs (e.g., `10.0.0.0/8,172.16.0.0/12`) or `*` behind a managed PaaS router so IP rate limits read the forwarded client IP safely.
- `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `MAIL_FROM`: Transactional SMTP credentials from a verified domain (SPF/DKIM configured).

GitHub `production` environment secrets:
- `PRODUCTION_DATABASE_URL`: Direct Neon Postgres URL for running `alembic upgrade head` during CD.
- `DEPLOY_HOOK_URL`: Host deploy webhook URL for the API (plus optional `ANALYTICS_WORKER_DEPLOY_HOOK_URL`, `WEBHOOK_WORKER_DEPLOY_HOOK_URL`, `EMAIL_WORKER_DEPLOY_HOOK_URL`).
- `PRODUCTION_HEALTH_URL`: Public `/health` URL used by the post-deploy smoke test (e.g., `https://snip.example.com/health`).

### Rollbacks

Because every build is tagged in GHCR with its full commit SHA (`ghcr.io/<owner>/snip:<commit-sha>`), rolling back means pointing your host at the previous good SHA tag (or triggering `workflow_dispatch` on `deploy.yml` with `image_tag=<previous-sha>`), without rolling forward broken image layers.
