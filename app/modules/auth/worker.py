import asyncio
import logging

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import engine
from app.core.email import send_email
from app.core.olly import setup_olly, shutdown_olly
from app.core.queue import Job, complete
from app.core.worker import run_worker
from app.modules.auth.service import cleanup_expired_auth_records

EMAILS_QUEUE = "emails"

logger = logging.getLogger(__name__)


async def handle_email_job(session: AsyncSession, job: Job) -> None:
    """Deliver a queued auth email and delete the job in one transaction."""
    payload = job.payload
    await send_email(
        recipient=str(payload["recipient"]),
        subject=str(payload["subject"]),
        body=str(payload["body"]),
    )
    await complete(session, job.id, commit=False)


async def periodic_auth_cleanup(session: AsyncSession) -> None:
    """Clean up expired sessions and used/expired email tokens."""
    sessions_deleted, tokens_deleted = await cleanup_expired_auth_records(session)
    if sessions_deleted or tokens_deleted:
        logger.info(
            "Auth cleanup removed %s expired sessions and %s stale email tokens.",
            sessions_deleted,
            tokens_deleted,
        )


def main() -> None:
    setup_olly("snip-email-worker", sync_engine=engine.sync_engine)
    try:
        asyncio.run(
            run_worker(
                queue=EMAILS_QUEUE,
                handler=handle_email_job,
                periodic_task=periodic_auth_cleanup,
                periodic_interval=300.0,
            )
        )
    finally:
        shutdown_olly()


if __name__ == "__main__":
    main()
