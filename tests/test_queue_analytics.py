import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select

from app.core.db import SessionFactory
from app.core.queue import (
    Job,
    claim,
    complete,
    enqueue,
    get_archived_jobs,
    get_job_state,
    get_queue_count,
    make_job_due,
)
from app.core.security import generate_token, hash_password, hash_token
from app.core.worker import process_one_batch
from app.modules.analytics.service import record_click
from app.modules.analytics.worker import CLICKS_QUEUE, handle_click_job
from app.modules.auth.models import EmailToken
from app.modules.auth.models import Session as AuthSession
from app.modules.auth.service import cleanup_expired_auth_records
from app.modules.users.models import User
from tests.conftest import AuthUserContext

pytestmark = pytest.mark.anyio


# ==================================================
# 1. QUEUE MECHANICS: SKIP LOCKED, 3 WORKERS, VISIBILITY TIMEOUT, DLQ
# ==================================================


async def test_three_concurrent_workers_skip_locked_no_double_processing():
    """Three concurrent workers process jobs in parallel with zero double-claiming."""
    queue_name = f"test_q_{uuid.uuid4().hex[:8]}"
    total_jobs = 15

    async with SessionFactory() as db:
        for i in range(total_jobs):
            await enqueue(db, queue_name, {"seq": i}, commit=False)
        await db.commit()

    processed_seqs: list[int] = []
    lock = asyncio.Lock()

    async def worker_fn(worker_id: int) -> None:
        while True:

            async def _handle(session, job: Job) -> None:
                # Small yield to maximize concurrency overlap
                await asyncio.sleep(0.01)
                async with lock:
                    processed_seqs.append(int(job.payload["seq"]))
                await complete(session, job.id, commit=False)

            claimed = await process_one_batch(
                queue=queue_name,
                handler=_handle,
                batch_size=2,
            )
            if claimed == 0:
                break

    await asyncio.gather(worker_fn(1), worker_fn(2), worker_fn(3))

    assert len(processed_seqs) == total_jobs
    assert sorted(processed_seqs) == list(range(total_jobs))

    async with SessionFactory() as db:
        assert await get_queue_count(db, queue_name) == 0


async def test_visibility_timeout_reclaims_crashed_job():
    """A job whose visibility lock expires can be reclaimed by another worker."""
    queue_name = f"test_vis_{uuid.uuid4().hex[:8]}"

    async with SessionFactory() as db:
        job = await enqueue(db, queue_name, {"task": "vis"})

        # Worker 1 claims with 1s visibility timeout
        claimed1 = await claim(db, queue_name, visibility_timeout=1)
        assert len(claimed1) == 1
        assert claimed1[0].id == job.id
        assert claimed1[0].attempts == 1

        # Immediately after claiming, lock is still valid -> Worker 2 gets nothing
        claimed2 = await claim(db, queue_name, visibility_timeout=1)
        assert claimed2 == []

        # Wait past 1s visibility timeout -> Worker 2 reclaims and completes it
        await asyncio.sleep(1.2)
        claimed3 = await claim(db, queue_name, visibility_timeout=10)
        assert len(claimed3) == 1
        assert claimed3[0].id == job.id
        assert claimed3[0].attempts == 2

        await complete(db, job.id, queue=queue_name, commit=True)


async def test_failing_job_retries_with_backoff_then_dead_letters():
    """Failing jobs retry with backoff and archive to pgmq dead-letter after max."""
    queue_name = f"test_dlq_{uuid.uuid4().hex[:8]}"
    max_attempts = 3

    async with SessionFactory() as db:
        job = await enqueue(
            db,
            queue_name,
            {"poison": True},
            max_attempts=max_attempts,
        )
        job_id = job.id

    async def always_fails(_session, _job: Job) -> None:
        raise RuntimeError("Simulated consumer failure")

    # Run attempts 1 and 2 -> fail & push vt forward via retry_later
    for expected_attempt in range(1, max_attempts):
        async with SessionFactory() as db:
            await make_job_due(db, queue_name, job_id)

        count = await process_one_batch(
            queue=queue_name,
            handler=always_fails,
            base_retry_delay=5,
        )
        assert count == 1

        async with SessionFactory() as db:
            db_job = await get_job_state(db, queue_name, job_id)
            assert db_job is not None
            assert db_job.attempts == expected_attempt
            assert db_job.run_after > datetime.now(UTC)

    # Attempt 3 (max_attempts) -> archived via pgmq.archive()
    async with SessionFactory() as db:
        await make_job_due(db, queue_name, job_id)

    count_final = await process_one_batch(queue=queue_name, handler=always_fails)
    assert count_final == 1

    async with SessionFactory() as db:
        assert await get_job_state(db, queue_name, job_id) is None
        archived = await get_archived_jobs(db, queue_name)
        matching = [d for d in archived if d.original_job_id == job_id]
        assert len(matching) == 1
        dead_row = matching[0]
        assert dead_row.queue == queue_name
        assert dead_row.attempts == max_attempts
        assert dead_row.payload == {"poison": True}


# ==================================================
# 2. IDEMPOTENCY & ANALYTICS END-TO-END FLOW
# ==================================================


async def test_record_click_is_idempotent_by_event_id(
    verified_user: AuthUserContext,
):
    """At-least-once redelivery with the same event_id never double-counts."""
    created = (
        await verified_user.client.post(
            "/api/v1/links",
            headers=verified_user.cookie_headers,
            json={"url": "https://example.com/idempotent"},
        )
    ).json()
    link_id = created["id"]
    code = created["code"]
    event_id = uuid.uuid4().hex
    payload = {
        "event_id": event_id,
        "link_id": link_id,
        "owner_id": verified_user.user.id,
        "clicked_at": datetime.now(UTC).isoformat(),
        "referrer": "https://news.ycombinator.com",
        "user_agent": "pytest-agent",
    }

    async with SessionFactory() as db:
        first = await record_click(db, payload)
        await db.commit()
        assert first is True

    async with SessionFactory() as db:
        second = await record_click(db, payload)
        await db.commit()
        assert second is False

    stats_res = await verified_user.client.get(f"/api/v1/links/{code}/stats")
    assert stats_res.status_code == 200
    assert stats_res.json()["total_clicks"] == 1


async def test_redirect_enqueues_click_and_worker_updates_stats(
    client: httpx.AsyncClient,
    verified_user: AuthUserContext,
    unverified_user: AuthUserContext,
):
    """
    Redirect returns 302 immediately and schedules click enqueue via BackgroundTasks;
    analytics worker drains the backlog and updates stats endpoint;
    ownership check returns 404 to other users.
    """
    created = (
        await verified_user.client.post(
            "/api/v1/links",
            headers=verified_user.cookie_headers,
            json={"url": "https://example.com/tracked-link"},
        )
    ).json()
    code = created["code"]

    # 1. Perform 2 redirects with referrer & user-agent
    for i in range(2):
        res = await client.get(
            f"/{code}",
            headers={
                "Referer": f"https://ref{i}.example.org",
                "User-Agent": "SnipTestBrowser/1.0",
            },
            follow_redirects=False,
        )
        assert res.status_code == 302

    # 2. Before worker runs, stats still show 0 clicks
    pre_stats = (await verified_user.client.get(f"/api/v1/links/{code}/stats")).json()
    assert pre_stats["total_clicks"] == 0
    assert pre_stats["last_clicked_at"] is None
    assert len(pre_stats["clicks_by_day"]) == 7

    # 3. Drain clicks queue via analytics worker
    while True:
        drained = await process_one_batch(CLICKS_QUEUE, handle_click_job, batch_size=50)
        if drained == 0:
            break

    # 4. Stats now reflect both clicks and today's bucket
    post_stats_res = await verified_user.client.get(f"/api/v1/links/{code}/stats")
    assert post_stats_res.status_code == 200
    stats = post_stats_res.json()
    assert stats["code"] == code
    assert stats["total_clicks"] == 2
    assert stats["last_clicked_at"] is not None
    assert len(stats["clicks_by_day"]) == 7
    assert stats["clicks_by_day"][-1]["clicks"] == 2

    # 5. Another user requesting stats gets 404 (not 403)
    other_stats = await unverified_user.client.get(f"/api/v1/links/{code}/stats")
    assert other_stats.status_code == 404
    assert other_stats.json()["code"] == "NOT_FOUND"


# ==================================================
# 3. AUTH PERIODIC CLEANUP
# ==================================================


async def test_auth_periodic_cleanup_deletes_expired_sessions_and_tokens():
    """Auth worker periodic cleanup removes expired sessions & used/expired tokens."""
    now = datetime.now(UTC)
    email = f"cleanup_{uuid.uuid4().hex[:8]}@example.com"

    async with SessionFactory() as db:
        user = User(
            email=email,
            password_hash=hash_password("CleanupPass123!"),
            email_verified_at=now,
        )
        db.add(user)
        await db.flush()

        expired_session = AuthSession(
            user_id=user.id,
            token_hash=hash_token(generate_token()),
            csrf_token_hash=hash_token(generate_token()),
            expires_at=now - timedelta(hours=1),
            last_seen_at=now - timedelta(hours=1),
        )
        active_session = AuthSession(
            user_id=user.id,
            token_hash=hash_token(generate_token()),
            csrf_token_hash=hash_token(generate_token()),
            expires_at=now + timedelta(days=10),
            last_seen_at=now,
        )
        used_token = EmailToken(
            user_id=user.id,
            token_hash=hash_token(generate_token()),
            purpose="verify_email",
            expires_at=now + timedelta(hours=10),
            used_at=now - timedelta(minutes=5),
        )
        valid_token = EmailToken(
            user_id=user.id,
            token_hash=hash_token(generate_token()),
            purpose="reset_password",
            expires_at=now + timedelta(hours=1),
        )
        db.add_all([expired_session, active_session, used_token, valid_token])
        await db.commit()
        user_id = user.id

    async with SessionFactory() as db:
        sessions_del, tokens_del = await cleanup_expired_auth_records(db, now=now)
        await db.commit()
        assert sessions_del >= 1
        assert tokens_del >= 1

    async with SessionFactory() as db:
        remaining_sessions = (
            (
                await db.execute(
                    select(AuthSession).where(AuthSession.user_id == user_id)
                )
            )
            .scalars()
            .all()
        )
        remaining_tokens = (
            (await db.execute(select(EmailToken).where(EmailToken.user_id == user_id)))
            .scalars()
            .all()
        )
        assert len(remaining_sessions) == 1
        assert len(remaining_tokens) == 1
