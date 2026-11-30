import json
import re
from contextvars import ContextVar, Token
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.olly import extract_context, get_tracer, inject_context

_QUEUE_NAME_RE = re.compile(r"^[a-zA-Z0-9_]+$")
_tracer = get_tracer(__name__)

# Tracks the active queue for the current coroutine/task so consumers calling
# complete(session, job.id) without passing `queue` remain completely unchanged.
_active_queue_ctx: ContextVar[str | None] = ContextVar(
    "pgmq_active_queue", default=None
)
_recent_job_queues: dict[int, str] = {}
_known_queues: set[str] = set()


@dataclass
class Job:
    """Queue message abstraction backed by pgmq.message_record."""

    id: int
    queue: str
    payload: dict[str, Any]
    attempts: int
    max_attempts: int
    run_after: datetime
    locked_until: datetime | None
    last_error: str | None
    created_at: datetime
    trace_context: dict[str, str] | None = None


@dataclass
class DeadJob:
    """Dead-lettered message record stored in pgmq archive table."""

    original_job_id: int
    queue: str
    payload: dict[str, Any]
    attempts: int
    last_error: str | None
    created_at: datetime
    failed_at: datetime | None = None


def set_active_queue(queue: str | None) -> Token[str | None]:
    """Bind the active queue name to the current async task context."""
    return _active_queue_ctx.set(queue)


def reset_active_queue(token: Token[str | None]) -> None:
    """Restore previous active queue context."""
    _active_queue_ctx.reset(token)


def _validate_queue_name(queue: str) -> str:
    if not _QUEUE_NAME_RE.match(queue):
        raise ValueError(f"Invalid queue name: {queue!r}")
    return queue


def _resolve_queue(queue: str | None, job_id: int) -> str:
    if queue is not None:
        return _validate_queue_name(queue)
    ctx_queue = _active_queue_ctx.get()
    if ctx_queue is not None:
        return _validate_queue_name(ctx_queue)
    recent = _recent_job_queues.get(job_id)
    if recent is not None:
        return _validate_queue_name(recent)
    raise ValueError(
        f"Cannot determine pgmq queue for job_id={job_id}. Pass queue=... explicitly."
    )


def _parse_jsonb(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, str):
        parsed = json.loads(value)
        return parsed if isinstance(parsed, dict) else {}
    if isinstance(value, dict):
        return value
    return dict(value)


async def _ensure_queue(session: AsyncSession, queue: str) -> None:
    _validate_queue_name(queue)
    if queue in _known_queues:
        return

    exists = (
        await session.execute(
            text("SELECT 1 FROM pgmq.meta WHERE queue_name = CAST(:q AS text)"),
            {"q": queue},
        )
    ).scalar()
    if not exists:
        await session.execute(
            text("SELECT pgmq.create(CAST(:q AS text))"),
            {"q": queue},
        )
    _known_queues.add(queue)


async def enqueue(
    session: AsyncSession,
    queue: str,
    payload: dict[str, Any],
    *,
    run_after: datetime | None = None,
    max_attempts: int = 5,
    commit: bool = True,
    trace_context: dict[str, str] | None = None,
) -> Job:
    """Enqueue a message into pgmq via pgmq.send() with W3C trace context."""
    active_ctx = trace_context if trace_context is not None else inject_context()
    parent_ctx = extract_context(trace_context) if trace_context else None

    with _tracer.start_as_current_span(
        "queue.enqueue",
        context=parent_ctx,
        attributes={"queue.name": queue, "queue.max_attempts": max_attempts},
    ) as span:
        # Refresh carrier if enqueue started a new span under parent_ctx or root
        propagated = inject_context() or active_ctx
        await _ensure_queue(session, queue)

        now = datetime.now(UTC)
        delay_ts = run_after or now
        headers: dict[str, Any] = {"max_attempts": max_attempts}
        if propagated:
            headers["trace_context"] = propagated

        stmt = text(
            """
            SELECT pgmq.send(
                CAST(:q AS text),
                CAST(:msg AS jsonb),
                CAST(:hdr AS jsonb),
                CAST(:delay AS timestamptz)
            )
            """
        )
        msg_id = int(
            (
                await session.execute(
                    stmt,
                    {
                        "q": queue,
                        "msg": json.dumps(payload),
                        "hdr": json.dumps(headers),
                        "delay": delay_ts,
                    },
                )
            ).scalar_one()
        )
        span.set_attribute("queue.job_id", msg_id)

        _recent_job_queues[msg_id] = queue
        if commit:
            await session.commit()

        return Job(
            id=msg_id,
            queue=queue,
            payload=payload,
            attempts=0,
            max_attempts=max_attempts,
            run_after=delay_ts,
            locked_until=None,
            last_error=None,
            created_at=now,
            trace_context=propagated or None,
        )


async def claim(
    session: AsyncSession,
    queue: str,
    *,
    batch_size: int = 10,
    visibility_timeout: int = 30,
    commit: bool = True,
) -> list[Job]:
    """
    Atomically claim up to `batch_size` due jobs from pgmq via pgmq.read().
    pgmq sets vt = now + visibility_timeout and increments read_ct internally
    using FOR UPDATE SKIP LOCKED.
    """
    await _ensure_queue(session, queue)

    stmt = text(
        """
        SELECT msg_id, read_ct, enqueued_at, last_read_at, vt, message, headers
        FROM pgmq.read(
            CAST(:q AS text),
            CAST(:vt AS integer),
            CAST(:qty AS integer)
        )
        """
    )
    rows = (
        (
            await session.execute(
                stmt,
                {"q": queue, "vt": visibility_timeout, "qty": batch_size},
            )
        )
        .mappings()
        .all()
    )

    jobs: list[Job] = []
    for row in rows:
        msg_id = int(row["msg_id"])
        headers = _parse_jsonb(row["headers"])
        payload = _parse_jsonb(row["message"])
        vt_ts = row["vt"]
        max_attempts = int(headers.get("max_attempts", 5))
        last_error = headers.get("last_error")
        raw_tc = headers.get("trace_context")
        job_tc = (
            {str(k): str(v) for k, v in raw_tc.items()}
            if isinstance(raw_tc, dict)
            else None
        )

        _recent_job_queues[msg_id] = queue
        jobs.append(
            Job(
                id=msg_id,
                queue=queue,
                payload=payload,
                attempts=int(row["read_ct"]),
                max_attempts=max_attempts,
                run_after=vt_ts,
                locked_until=vt_ts,
                last_error=str(last_error) if last_error is not None else None,
                created_at=row["enqueued_at"],
                trace_context=job_tc,
            )
        )

    if commit:
        await session.commit()

    return jobs


async def complete(
    session: AsyncSession,
    job_id: int,
    *,
    queue: str | None = None,
    commit: bool = False,
) -> None:
    """
    Delete a completed message from pgmq via pgmq.delete().
    Defaults to commit=False so deletion commits atomically with consumer work.
    """
    target_queue = _resolve_queue(queue, job_id)
    await session.execute(
        text("SELECT pgmq.delete(CAST(:q AS text), CAST(:msg_id AS bigint))"),
        {"q": target_queue, "msg_id": job_id},
    )
    if commit:
        await session.commit()


async def retry_later(
    session: AsyncSession,
    job_id: int,
    error: str,
    *,
    queue: str | None = None,
    attempts: int = 1,
    base_delay_seconds: int = 5,
    max_delay_seconds: int = 3600,
    commit: bool = True,
) -> datetime:
    """
    Push visibility timeout (`vt`) forward with exponential backoff via pgmq.set_vt().
    """
    target_queue = _resolve_queue(queue, job_id)
    delay = min(max_delay_seconds, base_delay_seconds * (2 ** max(0, attempts - 1)))
    next_run = datetime.now(UTC) + timedelta(seconds=delay)

    row = (
        await session.execute(
            text(
                """
                SELECT vt FROM pgmq.set_vt(
                    CAST(:q AS text),
                    CAST(:msg_id AS bigint),
                    CAST(:secs AS integer)
                )
                """
            ),
            {"q": target_queue, "msg_id": job_id, "secs": delay},
        )
    ).first()

    if commit:
        await session.commit()

    return row[0] if row is not None else next_run


async def dead_letter(
    session: AsyncSession,
    job: Job,
    error: str,
    *,
    commit: bool = True,
) -> DeadJob:
    """
    Archive an exhausted poison message via pgmq.archive(), moving it out of
    pgmq.q_<queue> into pgmq.a_<queue>.
    """
    target_queue = _validate_queue_name(job.queue)
    await session.execute(
        text("SELECT pgmq.archive(CAST(:q AS text), CAST(:msg_id AS bigint))"),
        {"q": target_queue, "msg_id": job.id},
    )
    if commit:
        await session.commit()

    return DeadJob(
        original_job_id=job.id,
        queue=target_queue,
        payload=job.payload,
        attempts=job.attempts,
        last_error=error[:2000],
        created_at=job.created_at,
        failed_at=datetime.now(UTC),
    )


async def get_queue_count(session: AsyncSession, queue: str) -> int:
    """Return total messages currently sitting in pgmq queue `q_<queue>`."""
    q = _validate_queue_name(queue)
    await _ensure_queue(session, q)
    count = (
        await session.execute(text(f"SELECT count(*) FROM pgmq.q_{q.lower()}"))
    ).scalar_one()
    return int(count or 0)


async def get_job_state(session: AsyncSession, queue: str, msg_id: int) -> Job | None:
    """Inspect a queued message's current pgmq metadata (read_ct, vt, message)."""
    q = _validate_queue_name(queue)
    row = (
        (
            await session.execute(
                text(
                    f"""
                SELECT msg_id, read_ct, enqueued_at, vt, message, headers
                FROM pgmq.q_{q.lower()}
                WHERE msg_id = :msg_id
                """
                ),
                {"msg_id": msg_id},
            )
        )
        .mappings()
        .first()
    )
    if row is None:
        return None
    headers = _parse_jsonb(row["headers"])
    return Job(
        id=int(row["msg_id"]),
        queue=q,
        payload=_parse_jsonb(row["message"]),
        attempts=int(row["read_ct"]),
        max_attempts=int(headers.get("max_attempts", 5)),
        run_after=row["vt"],
        locked_until=row["vt"],
        last_error=headers.get("last_error"),
        created_at=row["enqueued_at"],
    )


async def get_archived_jobs(session: AsyncSession, queue: str) -> list[DeadJob]:
    """Return all archived (dead-lettered) messages in pgmq.a_<queue>."""
    q = _validate_queue_name(queue)
    rows = (
        (
            await session.execute(
                text(
                    f"""
                SELECT msg_id, read_ct, enqueued_at, archived_at, message
                FROM pgmq.a_{q.lower()}
                ORDER BY msg_id ASC
                """
                )
            )
        )
        .mappings()
        .all()
    )
    return [
        DeadJob(
            original_job_id=int(r["msg_id"]),
            queue=q,
            payload=_parse_jsonb(r["message"]),
            attempts=int(r["read_ct"]),
            last_error=None,
            created_at=r["enqueued_at"],
            failed_at=r["archived_at"],
        )
        for r in rows
    ]


async def make_job_due(
    session: AsyncSession, queue: str, msg_id: int, *, commit: bool = True
) -> None:
    """Force a delayed/locked pgmq message to become immediately readable."""
    q = _validate_queue_name(queue)
    await session.execute(
        text("SELECT pgmq.set_vt(CAST(:q AS text), CAST(:msg_id AS bigint), -1)"),
        {"q": q, "msg_id": msg_id},
    )
    if commit:
        await session.commit()
