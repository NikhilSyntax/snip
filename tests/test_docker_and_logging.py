import asyncio
import json
import logging
import subprocess
import uuid

import httpx
import pytest

from app.core.db import SessionFactory
from app.core.olly import JsonLogFormatter
from app.core.queue import Job, complete, enqueue, get_queue_count
from app.core.worker import process_one_batch
from app.modules.analytics.worker import CLICKS_QUEUE, handle_click_job
from tests.conftest import AuthUserContext

pytestmark = pytest.mark.anyio


def test_docker_compose_config_is_valid():
    """Verify docker-compose.yml parses and resolves YAML anchors cleanly."""
    res = subprocess.run(
        ["docker", "compose", "config", "--quiet"],
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, f"docker compose config failed:\n{res.stderr}"


async def test_request_id_propagates_from_redirect_to_worker_logs(
    client: httpx.AsyncClient,
    verified_user: AuthUserContext,
    caplog: pytest.LogCaptureFixture,
):
    """Redirect echoes X-Request-ID and propagates it through click jobs & worker."""
    created = (
        await verified_user.client.post(
            "/api/v1/links",
            headers=verified_user.cookie_headers,
            json={"url": "https://example.com/traced"},
        )
    ).json()
    code = created["code"]
    trace_id = f"req_trace_{uuid.uuid4().hex[:8]}"

    res = await client.get(
        f"/{code}",
        headers={"X-Request-ID": trace_id},
        follow_redirects=False,
    )
    assert res.status_code == 302
    assert res.headers["X-Request-ID"] == trace_id

    caplog.set_level(logging.DEBUG)
    while await process_one_batch(CLICKS_QUEUE, handle_click_job, batch_size=50) > 0:
        pass

    formatter = JsonLogFormatter()
    worker_records = [
        json.loads(formatter.format(r))
        for r in caplog.records
        if "Processing click event" in r.getMessage()
    ]
    assert any(rec.get("request_id") == trace_id for rec in worker_records)


async def test_worker_graceful_shutdown_finishes_inflight_and_releases_rest():
    """
    When stop_event triggers mid-batch, the worker finishes the in-flight job,
    releases remaining claimed jobs back to the queue, and loses zero jobs.
    """
    queue_name = f"test_graceful_{uuid.uuid4().hex[:8]}"
    async with SessionFactory() as db:
        for i in range(4):
            await enqueue(db, queue_name, {"seq": i}, commit=False)
        await db.commit()

    stop_event = asyncio.Event()
    processed_seqs: list[int] = []

    async def slow_handler(session, job: Job) -> None:
        # Simulate receiving SIGTERM while processing the first job
        stop_event.set()
        await asyncio.sleep(0.05)
        processed_seqs.append(int(job.payload["seq"]))
        await complete(session, job.id, commit=False)

    # Worker claims batch of 4, finishes job 0, sees stop_event, releases jobs 1..3
    count = await process_one_batch(
        queue=queue_name,
        handler=slow_handler,
        batch_size=4,
        visibility_timeout=30,
        stop_event=stop_event,
    )
    assert count == 1
    assert processed_seqs == [0]

    # Remaining 3 jobs must be immediately readable (not stuck for 30s vt)
    async with SessionFactory() as db:
        assert await get_queue_count(db, queue_name) == 3

    async def fast_handler(session, job: Job) -> None:
        processed_seqs.append(int(job.payload["seq"]))
        await complete(session, job.id, commit=False)

    drained = await process_one_batch(
        queue=queue_name,
        handler=fast_handler,
        batch_size=10,
    )
    assert drained == 3
    assert sorted(processed_seqs) == [0, 1, 2, 3]
