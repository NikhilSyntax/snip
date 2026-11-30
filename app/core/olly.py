from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
from collections.abc import Mapping
from contextvars import ContextVar, Token
from datetime import UTC, datetime
from functools import lru_cache
from typing import Any

from opentelemetry import metrics, propagate, trace
from opentelemetry.context import Context
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.instrumentation.redis import RedisInstrumentor
from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import (
    ConsoleMetricExporter,
    PeriodicExportingMetricReader,
)
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    ConsoleSpanExporter,
    SimpleSpanProcessor,
)

# ---------------------------------------------------------------------------
# Request ID context propagation (kept alongside trace_id for client headers)
# ---------------------------------------------------------------------------

_request_id_ctx: ContextVar[str | None] = ContextVar("snip_request_id", default=None)
_service_name_ctx: str = "snip"

_TRUTHY = {"1", "true", "yes", "on"}

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Snip API keys and webhook signing secrets
    (re.compile(r"\bsnip_[A-Za-z0-9_-]{6,}"), "snip_[REDACTED]"),
    (re.compile(r"\bwhsec_[A-Za-z0-9_-]{6,}"), "whsec_[REDACTED]"),
    # Bearer tokens
    (re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/=-]{6,}"), r"\1[REDACTED]"),
    # Passwords embedded in DB / Redis / HTTP URLs
    (
        re.compile(
            r"((?:postgres(?:ql)?(?:\+[a-z0-9]+)?|rediss?|amqps?|https?)://[^:/\s@]+:)([^@/\s]+)(@)"
        ),
        r"\1[REDACTED]\3",
    ),
    # Header/key-value secrets if inadvertently interpolated
    (
        re.compile(
            r"(?i)(x-api-key|x-snip-signature|authorization|cookie|set-cookie)\s*([:=])\s*([^\s,;'\"]+)"
        ),
        r"\1\2[REDACTED]",
    ),
)

_NOISY_LOGGERS = (
    "uvicorn.access",
    "httpx",
    "httpcore",
    "sqlalchemy.engine",
    "asyncio",
    "grpc",
)

_olly_state: dict[str, Any] = {
    "tracer_provider": None,
    "meter_provider": None,
    "redis_instrumented": False,
    "httpx_instrumented": False,
    "instrumented_engines": set(),
    "factory_installed": False,
}


def redact_secrets(value: str) -> str:
    """Scrub known secret formats (API keys, webhook secrets, URL credentials)."""
    redacted = value
    for pattern, replacement in _SECRET_PATTERNS:
        redacted = pattern.sub(replacement, redacted)
    return redacted


def get_request_id() -> str | None:
    """Return the active request_id for the current async context."""
    return _request_id_ctx.get()


def set_request_id(request_id: str | None) -> Token[str | None]:
    """Bind a request_id to the current async context."""
    return _request_id_ctx.set(request_id)


def reset_request_id(token: Token[str | None]) -> None:
    """Restore the previous request_id context."""
    _request_id_ctx.reset(token)


def get_current_trace_ids() -> tuple[str | None, str | None]:
    """Return (trace_id, span_id) hex strings for the active OTel span, if valid."""
    span = trace.get_current_span()
    ctx = span.get_span_context() if span is not None else None
    if ctx is not None and ctx.is_valid:
        return format(ctx.trace_id, "032x"), format(ctx.span_id, "016x")
    return None, None


class SecretRedactingFilter(logging.Filter):
    """Ensure third-party/application log records never emit raw secrets."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = redact_secrets(record.getMessage())
            if rendered != record.getMessage():
                record.msg = rendered
                record.args = ()
        except Exception:
            pass
        return True


class JsonLogFormatter(logging.Formatter):
    """Emit structured JSON log lines with trace_id, span_id, and request_id."""

    def format(self, record: logging.LogRecord) -> str:
        message = redact_secrets(record.getMessage())
        payload: dict[str, object] = {
            "timestamp": datetime.now(UTC).isoformat(),
            "level": record.levelname,
            "service": _service_name_ctx,
            "logger": record.name,
            "message": message,
        }

        trace_id = getattr(record, "trace_id", None)
        span_id = getattr(record, "span_id", None)
        if trace_id is None or span_id is None:
            cur_trace_id, cur_span_id = get_current_trace_ids()
            trace_id = trace_id or cur_trace_id
            span_id = span_id or cur_span_id

        if trace_id is not None:
            payload["trace_id"] = trace_id
            payload["span_id"] = span_id

        req_id = getattr(record, "request_id", None) or get_request_id()
        if req_id is not None:
            payload["request_id"] = req_id

        if record.exc_info:
            payload["exc_info"] = redact_secrets(self.formatException(record.exc_info))

        return json.dumps(payload, default=str)


# Convenience alias matching common OTel naming conventions
JsonFormatter = JsonLogFormatter


def _install_request_id_record_factory() -> None:
    """Attach active request_id / trace_id onto every LogRecord."""
    if _olly_state["factory_installed"]:
        return

    old_factory = logging.getLogRecordFactory()

    def record_factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
        record = old_factory(*args, **kwargs)
        if not hasattr(record, "request_id"):
            req_id = get_request_id()
            if req_id is not None:
                record.request_id = req_id
        if not hasattr(record, "trace_id"):
            trace_id, span_id = get_current_trace_ids()
            if trace_id is not None:
                record.trace_id = trace_id
                record.span_id = span_id
        return record

    logging.setLogRecordFactory(record_factory)
    _olly_state["factory_installed"] = True


def _resolve_log_level(level: int | str | None = None) -> int:
    if isinstance(level, int):
        return level
    raw = (level if isinstance(level, str) else os.getenv("LOG_LEVEL", "INFO")).strip()
    resolved = logging.getLevelName(raw.upper())
    return resolved if isinstance(resolved, int) else logging.INFO


def configure_logging(
    level: int | str | None = None,
    *,
    service_name: str | None = None,
) -> None:
    """Configure root logger to emit structured JSON logs to stdout."""
    global _service_name_ctx
    if service_name:
        _service_name_ctx = service_name

    _install_request_id_record_factory()
    resolved_level = _resolve_log_level(level)

    root = logging.getLogger()
    root.setLevel(resolved_level)

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonLogFormatter())
    handler.addFilter(SecretRedactingFilter())

    root.handlers.clear()
    root.addHandler(handler)

    for noisy in _NOISY_LOGGERS:
        logging.getLogger(noisy).setLevel(logging.WARNING)


@lru_cache(maxsize=1)
def _detect_version() -> str:
    env_ver = os.getenv("OTEL_SERVICE_VERSION") or os.getenv("APP_VERSION")
    if env_ver:
        return env_ver.strip()
    try:
        sha = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            stderr=subprocess.DEVNULL,
            timeout=1.0,
            text=True,
        ).strip()
        if sha:
            return sha
    except Exception:
        pass
    return "0.1.0"


def _detect_environment() -> str:
    env = os.getenv("APP_ENV") or os.getenv("ENVIRONMENT")
    if env:
        return env.strip()
    base_url = os.getenv("BASE_URL", "")
    if "localhost" in base_url or "127.0.0.1" in base_url or not base_url:
        return "local"
    return "production"


def _build_resource(service_name: str) -> Resource:
    effective_name = os.getenv("OTEL_SERVICE_NAME", "").strip() or service_name
    return Resource.create(
        {
            "service.name": effective_name,
            "service.version": _detect_version(),
            "deployment.environment": _detect_environment(),
        }
    )


def _create_otlp_exporters() -> tuple[Any, Any]:
    protocol = os.getenv("OTEL_EXPORTER_OTLP_PROTOCOL", "").strip().lower()
    endpoint = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip()
    if protocol == "http/protobuf" or ":4318" in endpoint:
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import (
            OTLPMetricExporter,
        )
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
            OTLPSpanExporter,
        )

        return OTLPSpanExporter(), OTLPMetricExporter()

    from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import (
        OTLPMetricExporter,
    )
    from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import (
        OTLPSpanExporter,
    )

    return OTLPSpanExporter(), OTLPMetricExporter()


def setup_olly(
    service_name: str,
    *,
    app: Any = None,
    sync_engine: Any = None,
    log_level: int | str | None = None,
    force: bool = False,
) -> None:
    """
    Configure structured logging, OpenTelemetry traces/metrics, and
    framework auto-instrumentation for an API or worker process.

    Exporter selection is controlled strictly via environment variables:
    - OTEL_EXPORTER_OTLP_ENDPOINT set -> OTLP exporter
    - else OLLY_CONSOLE=true -> Console exporter
    - else -> No exporter (still attaches trace_id/span_id to logs and propagation)

    Telemetry initialization errors never crash the application.
    """
    effective_name = os.getenv("OTEL_SERVICE_NAME", "").strip() or service_name
    configure_logging(level=log_level, service_name=effective_name)

    try:
        already_configured = _olly_state["tracer_provider"] is not None
        if force or not already_configured:
            if already_configured:
                shutdown_olly()

            resource = _build_resource(effective_name)
            tracer_provider = TracerProvider(resource=resource)

            otlp_endpoint = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip()
            console_enabled = os.getenv("OLLY_CONSOLE", "").strip().lower() in _TRUTHY

            metric_readers: list[Any] = []
            if otlp_endpoint:
                span_exporter, metric_exporter = _create_otlp_exporters()
                tracer_provider.add_span_processor(BatchSpanProcessor(span_exporter))
                metric_readers.append(PeriodicExportingMetricReader(metric_exporter))
            elif console_enabled:
                tracer_provider.add_span_processor(
                    SimpleSpanProcessor(ConsoleSpanExporter())
                )
                metric_readers.append(
                    PeriodicExportingMetricReader(
                        ConsoleMetricExporter(),
                        export_interval_millis=60000,
                    )
                )

            trace.set_tracer_provider(tracer_provider)
            meter_provider = MeterProvider(
                resource=resource, metric_readers=metric_readers
            )
            metrics.set_meter_provider(meter_provider)

            _olly_state["tracer_provider"] = tracer_provider
            _olly_state["meter_provider"] = meter_provider

        if app is not None and not getattr(
            app, "_is_instrumented_by_opentelemetry", False
        ):
            FastAPIInstrumentor.instrument_app(app, excluded_urls="health")

        if sync_engine is not None:
            engine_id = id(sync_engine)
            if engine_id not in _olly_state["instrumented_engines"]:
                SQLAlchemyInstrumentor().instrument(engine=sync_engine)
                _olly_state["instrumented_engines"].add(engine_id)

        if not _olly_state["redis_instrumented"]:
            RedisInstrumentor().instrument()
            _olly_state["redis_instrumented"] = True

        if not _olly_state["httpx_instrumented"]:
            HTTPXClientInstrumentor().instrument()
            _olly_state["httpx_instrumented"] = True
    except Exception:
        logging.getLogger(__name__).warning(
            "OpenTelemetry setup failed; continuing with structured JSON logging only.",
            exc_info=True,
        )


def shutdown_olly() -> None:
    """Flush and shut down configured OpenTelemetry providers cleanly."""
    tracer_provider = _olly_state.get("tracer_provider")
    if tracer_provider is not None:
        try:
            tracer_provider.force_flush()
            tracer_provider.shutdown()
        except Exception:
            pass
        _olly_state["tracer_provider"] = None

    meter_provider = _olly_state.get("meter_provider")
    if meter_provider is not None:
        try:
            meter_provider.shutdown()
        except Exception:
            pass
        _olly_state["meter_provider"] = None


def get_tracer(name: str) -> trace.Tracer:
    """Return an OpenTelemetry tracer for manual spans."""
    return trace.get_tracer(name)


def get_meter(name: str) -> metrics.Meter:
    """Return an OpenTelemetry meter for domain counters/histograms."""
    return metrics.get_meter(name)


def inject_context() -> dict[str, str]:
    """Serialize the active W3C trace context (e.g. traceparent) into a dict."""
    carrier: dict[str, str] = {}
    try:
        propagate.inject(carrier)
    except Exception:
        return {}
    return carrier


def extract_context(carrier: Mapping[str, Any] | None) -> Context | None:
    """Reconstruct an OTel parent Context from a carrier dict saved in a job."""
    if not carrier:
        return None
    str_carrier = {str(k): str(v) for k, v in carrier.items() if v is not None}
    if not str_carrier:
        return None
    try:
        return propagate.extract(str_carrier)
    except Exception:
        return None
