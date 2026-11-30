import json
import logging
import os
import subprocess
import sys
import uuid

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)

from app.core.olly import (
    JsonLogFormatter,
    configure_logging,
    get_tracer,
    redact_secrets,
    setup_olly,
)
from app.core.worker import process_one_batch
from app.modules.analytics.worker import CLICKS_QUEUE, handle_click_job
from tests.conftest import AuthUserContext

pytestmark = pytest.mark.anyio


def test_json_log_format_includes_level_and_trace_id() -> None:
    setup_olly("snip-test")
    tracer = get_tracer("tests.logging")
    formatter = JsonLogFormatter()

    with tracer.start_as_current_span("test.operation") as span:
        ctx = span.get_span_context()
        record = logging.LogRecord(
            name="tests.logging",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg="hello structured world",
            args=(),
            exc_info=None,
        )
        parsed = json.loads(formatter.format(record))

    assert parsed["level"] == "INFO"
    assert parsed["logger"] == "tests.logging"
    assert parsed["message"] == "hello structured world"
    assert parsed["trace_id"] == format(ctx.trace_id, "032x")
    assert parsed["span_id"] == format(ctx.span_id, "016x")
    assert "timestamp" in parsed


def test_log_level_controlled_by_env_var(monkeypatch: pytest.MonkeyPatch) -> None:
    try:
        monkeypatch.setenv("LOG_LEVEL", "WARNING")
        configure_logging()
        assert logging.getLogger().level == logging.WARNING

        monkeypatch.setenv("LOG_LEVEL", "DEBUG")
        configure_logging()
        assert logging.getLogger().level == logging.DEBUG
        assert logging.getLogger("uvicorn.access").level == logging.WARNING
        assert logging.getLogger("httpcore").level == logging.WARNING

        # Invalid value falls back safely to INFO without crashing
        monkeypatch.setenv("LOG_LEVEL", "NOT_A_REAL_LEVEL")
        configure_logging()
        assert logging.getLogger().level == logging.INFO
    finally:
        monkeypatch.setenv("LOG_LEVEL", "INFO")
        configure_logging()


def test_olly_console_exporter_prints_spans_via_env() -> None:
    env = os.environ.copy()
    env["OLLY_CONSOLE"] = "true"
    env["LOG_LEVEL"] = "INFO"
    env.pop("OTEL_EXPORTER_OTLP_ENDPOINT", None)

    code = "\n".join(
        [
            "import logging",
            "from app.core.olly import get_tracer, setup_olly, shutdown_olly",
            "setup_olly('snip-console-test')",
            "with get_tracer('test').start_as_current_span('console.span'):",
            "    logging.getLogger('test').info('console log check')",
            "shutdown_olly()",
        ]
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=True,
    )
    assert '"level": "INFO"' in proc.stdout
    assert '"message": "console log check"' in proc.stdout
    assert '"name": "console.span"' in proc.stdout
    assert '"service.name": "snip-console-test"' in proc.stdout


async def test_trace_context_propagates_across_queue_and_worker(
    verified_user: AuthUserContext,
    caplog: pytest.LogCaptureFixture,
) -> None:
    exporter = InMemorySpanExporter()
    provider = trace.get_tracer_provider()
    assert hasattr(provider, "add_span_processor")
    provider.add_span_processor(SimpleSpanProcessor(exporter))

    try:
        alias = f"trace-{uuid.uuid4().hex[:6]}"
        create_resp = await verified_user.client.post(
            "/api/v1/links",
            headers=verified_user.cookie_headers,
            json={"url": "https://example.com/otel", "alias": alias},
        )
        assert create_resp.status_code == 201

        # Drain any prior spans before measuring the redirect -> queue -> worker flow
        exporter.clear()
        caplog.clear()
        caplog.set_level(logging.DEBUG)

        redir = await verified_user.client.get(f"/{alias}", follow_redirects=False)
        assert redir.status_code == 302

        while (
            await process_one_batch(CLICKS_QUEUE, handle_click_job, batch_size=50) > 0
        ):
            pass

        spans = exporter.get_finished_spans()
        span_names = {s.name: s for s in spans}
        assert "links.resolve" in span_names
        assert "queue.enqueue" in span_names
        assert "queue.process" in span_names

        expected_trace_id = span_names["links.resolve"].context.trace_id
        assert span_names["queue.enqueue"].context.trace_id == expected_trace_id
        assert span_names["queue.process"].context.trace_id == expected_trace_id

        expected_trace_hex = format(expected_trace_id, "032x")
        formatter = JsonLogFormatter()
        worker_logs = [
            json.loads(formatter.format(rec))
            for rec in caplog.records
            if "Processing click event" in rec.getMessage()
        ]
        assert any(entry.get("trace_id") == expected_trace_hex for entry in worker_logs)
    finally:
        exporter.shutdown()


async def test_secrets_redacted_from_logs_and_absent_from_spans(
    verified_user: AuthUserContext,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Unit check on direct redaction
    sample_db_url = "postgresql+asyncpg://snip:super_secret_pw@db:5432/snip"
    redacted_db = redact_secrets(f"Connecting to {sample_db_url}")
    assert "super_secret_pw" not in redacted_db
    assert "[REDACTED]" in redacted_db

    exporter = InMemorySpanExporter()
    provider = trace.get_tracer_provider()
    assert hasattr(provider, "add_span_processor")
    provider.add_span_processor(SimpleSpanProcessor(exporter))

    try:
        exporter.clear()
        caplog.clear()
        caplog.set_level(logging.DEBUG)

        # Authenticated request via Bearer + X-API-Key
        resp1 = await verified_user.client.get(
            "/api/v1/links",
            headers=verified_user.api_key_headers,
        )
        assert resp1.status_code == 200

        resp2 = await verified_user.client.get(
            "/api/v1/links",
            headers=verified_user.bearer_headers,
        )
        assert resp2.status_code == 200

        # Create a new API key and register a webhook (secret returned once)
        key_resp = await verified_user.client.post(
            "/api/v1/auth/api-keys",
            headers=verified_user.cookie_headers,
            json={"name": "olly-secret-test"},
        )
        assert key_resp.status_code == 201
        created_raw_key = key_resp.json()["key"]

        wh_resp = await verified_user.client.post(
            "/api/v1/webhooks",
            headers=verified_user.cookie_headers,
            json={"url": "https://example.com/hook", "events": ["link.milestone"]},
        )
        assert wh_resp.status_code == 201
        created_wh_secret = wh_resp.json()["secret"]

        formatter = JsonLogFormatter()
        all_log_text = "\n".join(formatter.format(rec) for rec in caplog.records)
        all_span_text = "\n".join(
            f"{s.name} {dict(s.attributes or {})}"
            for s in exporter.get_finished_spans()
        )

        for secret in (
            verified_user.api_key,
            verified_user.session_token,
            created_raw_key,
            created_wh_secret,
        ):
            assert secret not in all_log_text
            assert secret not in all_span_text
    finally:
        exporter.shutdown()
