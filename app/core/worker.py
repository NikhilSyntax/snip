import asyncio
import logging
import signal
import time
from collections.abc import Awaitable, Callable

from opentelemetry.trace import Status, StatusCode
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import SessionFactory, engine
from app.core.olly import (
    extract_context,
    get_meter,
    get_tracer,
    reset_request_id,
    set_request_id,
)
from app.core.queue import (
    Job,
    claim,
    dead_letter,
    make_job_due,
    reset_active_queue,
    retry_later,
    set_active_queue,
)

logger = logging.getLogger(__name__)
_tracer = get_tracer(__name__)
_meter = get_meter(__name__)
_jobs_processed = _meter.create_counter(
    "snip.worker.jobs.processed",
    description="Total background jobs completed cleanly",
)
_jobs_failed = _meter.create_counter(
    "snip.worker.jobs.failed",
    description="Total background job executions that raised an error",
)

JobHandler = Callable[[AsyncSession, Job], Awaitable[None]]
PeriodicTask = Callable[[AsyncSession], Awaitable[None]]


async def process_one_batch(
    queue: str,
    handler: JobHandler,
    *,
    batch_size: int = 10,
    visibility_timeout: int = 30,
    base_retry_delay: int = 5,
    stop_event: asyncio.Event | None = None,
) -> int:
    """
    Claim up to `batch_size` jobs from `queue` and process each in its own transaction.
    If `stop_event` is triggered mid-batch, finishes the current in-flight job,
    releases remaining claimed jobs immediately, and exits cleanly.
    Returns the number of jobs processed/claimed.
    """
    async with SessionFactory() as claim_session:
        jobs = await claim(
            claim_session,
            queue,
            batch_size=batch_size,
            visibility_timeout=visibility_timeout,
            commit=True,
        )

    if jobs:
        logger.debug("Claimed %s jobs from queue '%s'.", len(jobs), queue)

    processed = 0
    for idx, job in enumerate(jobs):
        if stop_event is not None and stop_event.is_set():
            # Release remaining claimed jobs so other workers don't wait for vt expiry
            async with SessionFactory() as release_session:
                for remaining_job in jobs[idx:]:
                    await make_job_due(
                        release_session, queue, remaining_job.id, commit=False
                    )
                await release_session.commit()
            logger.info(
                "Worker stopping cleanly; released %s unprocessed jobs on '%s'.",
                len(jobs) - idx,
                queue,
            )
            break

        queue_token = set_active_queue(queue)
        req_id = job.payload.get("request_id")
        req_token = set_request_id(str(req_id)) if req_id else None
        parent_ctx = extract_context(job.trace_context)

        try:
            with _tracer.start_as_current_span(
                "queue.process",
                context=parent_ctx,
                attributes={
                    "queue.name": queue,
                    "queue.job_id": job.id,
                    "queue.attempt": job.attempts,
                },
            ) as span:
                try:
                    async with SessionFactory() as job_session:
                        await handler(job_session, job)
                        await job_session.commit()
                    processed += 1
                    _jobs_processed.add(1, {"queue.name": queue})
                except Exception as exc:
                    span.record_exception(exc)
                    span.set_status(Status(StatusCode.ERROR, str(exc)))
                    _jobs_failed.add(1, {"queue.name": queue})
                    if job.attempts >= job.max_attempts:
                        logger.error(
                            "Job %s on queue '%s' failed permanently (attempt %s/%s); "
                            "dead-lettering: %s",
                            job.id,
                            queue,
                            job.attempts,
                            job.max_attempts,
                            exc,
                            exc_info=True,
                        )
                    else:
                        logger.warning(
                            "Job %s on queue '%s' failed (attempt %s/%s); "
                            "scheduling retry: %s",
                            job.id,
                            queue,
                            job.attempts,
                            job.max_attempts,
                            exc,
                        )
                    async with SessionFactory() as err_session:
                        if job.attempts >= job.max_attempts:
                            await dead_letter(err_session, job, str(exc), commit=True)
                        else:
                            await retry_later(
                                err_session,
                                job.id,
                                str(exc),
                                queue=queue,
                                attempts=job.attempts,
                                base_delay_seconds=base_retry_delay,
                                commit=True,
                            )
        finally:
            if req_token is not None:
                reset_request_id(req_token)
            reset_active_queue(queue_token)

    return processed if stop_event and stop_event.is_set() else len(jobs)


def _install_shutdown_signals(stop_event: asyncio.Event) -> None:
    """Register SIGINT and SIGTERM handlers for graceful shutdown."""
    loop = asyncio.get_running_loop()

    def _trigger_stop(*_args: object) -> None:
        logger.info("Shutdown signal received; stopping worker after current job...")
        stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _trigger_stop)
        except NotImplementedError:
            # Windows ProactorEventLoop does not implement loop.add_signal_handler
            signal.signal(sig, _trigger_stop)


async def run_worker(
    queue: str,
    handler: JobHandler,
    *,
    batch_size: int = 10,
    visibility_timeout: int = 30,
    min_poll_interval: float = 2.0,
    max_poll_interval: float = 10.0,
    periodic_task: PeriodicTask | None = None,
    periodic_interval: float = 300.0,
    stop_event: asyncio.Event | None = None,
) -> None:
    """
    Generic polling worker loop with exponential idle backoff (Neon-friendly)
    and clean shutdown support.
    """
    shutdown = stop_event or asyncio.Event()
    if stop_event is None:
        _install_shutdown_signals(shutdown)

    poll_delay = min_poll_interval
    last_periodic_run = 0.0

    logger.info("Worker started for queue '%s'.", queue)

    try:
        while not shutdown.is_set():
            now_mono = time.monotonic()
            if (
                periodic_task is not None
                and (now_mono - last_periodic_run) >= periodic_interval
            ):
                try:
                    async with SessionFactory() as cleanup_session:
                        await periodic_task(cleanup_session)
                        await cleanup_session.commit()
                    last_periodic_run = now_mono
                except Exception as exc:
                    logger.exception(
                        "Periodic task error on queue '%s': %s", queue, exc
                    )

            claimed_count = await process_one_batch(
                queue=queue,
                handler=handler,
                batch_size=batch_size,
                visibility_timeout=visibility_timeout,
                stop_event=shutdown,
            )

            if shutdown.is_set():
                break

            if claimed_count > 0:
                # Immediately poll again without sleeping when draining a backlog
                poll_delay = min_poll_interval
                continue

            # Back off when empty to avoid waking Neon unnecessarily
            try:
                await asyncio.wait_for(shutdown.wait(), timeout=poll_delay)
            except TimeoutError:
                pass

            poll_delay = min(max_poll_interval, poll_delay * 2.0)
    finally:
        await engine.dispose()
        logger.info("Worker stopped cleanly for queue '%s'.", queue)
