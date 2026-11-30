import asyncio
import logging

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import engine
from app.core.olly import setup_olly, shutdown_olly
from app.core.queue import Job, complete
from app.core.worker import run_worker
from app.modules.analytics.service import record_click

CLICKS_QUEUE = "clicks"

logger = logging.getLogger(__name__)


async def handle_click_job(session: AsyncSession, job: Job) -> None:
    """Record click telemetry and delete the job in one transaction."""
    logger.debug(
        "Processing click event for link_id=%s",
        job.payload.get("link_id"),
    )
    await record_click(session, job.payload)
    await complete(session, job.id, commit=False)


def main() -> None:
    setup_olly("snip-analytics-worker", sync_engine=engine.sync_engine)
    try:
        asyncio.run(run_worker(queue=CLICKS_QUEUE, handler=handle_click_job))
    finally:
        shutdown_olly()


if __name__ == "__main__":
    main()
