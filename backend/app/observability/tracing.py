"""OpenTelemetry tracer provider and FastAPI instrumentation.

Spans are always created while observability is enabled, so log lines carry trace ids even
when nothing collects the traces. They are exported over OTLP/HTTP only when an endpoint is
configured; a collector that is down only costs failed background exports, never requests.
"""

from __future__ import annotations

import logging

from fastapi import FastAPI
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.sdk.resources import SERVICE_NAME, Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, ConsoleSpanExporter, SimpleSpanProcessor

logger = logging.getLogger("sql_agent")

_exporters: set[str] = set()  # exporters already attached, so repeated app builds don't stack them


def setup_tracing(
    *, service_name: str, otlp_endpoint: str | None = None, console: bool = False
) -> TracerProvider:
    """Install (once per process) the global tracer provider and attach the configured exporters."""
    provider = trace.get_tracer_provider()
    if not isinstance(provider, TracerProvider):
        provider = TracerProvider(resource=Resource.create({SERVICE_NAME: service_name}))
        trace.set_tracer_provider(provider)
    if otlp_endpoint:
        url = otlp_endpoint.rstrip("/")
        if not url.endswith("/v1/traces"):
            url += "/v1/traces"
        if url not in _exporters:
            provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=url, timeout=5)))
            _exporters.add(url)
            logger.info("otlp_trace_export_enabled", extra={"endpoint": url})
    if console and "console" not in _exporters:
        provider.add_span_processor(SimpleSpanProcessor(ConsoleSpanExporter()))
        _exporters.add("console")
    return provider


def instrument_fastapi(app: FastAPI, provider: TracerProvider) -> None:
    """One server span per request. The per-message ASGI send/receive spans are skipped: an SSE
    response would otherwise produce one span per streamed token. /metrics is not traced."""
    FastAPIInstrumentor.instrument_app(
        app, tracer_provider=provider, excluded_urls=r"/metrics(\?|$)", exclude_spans=["receive", "send"],
    )


def flush_tracing() -> None:
    provider = trace.get_tracer_provider()
    if isinstance(provider, TracerProvider):
        provider.force_flush(timeout_millis=3000)


def current_trace_id() -> str | None:
    ctx = trace.get_current_span().get_span_context()
    return format(ctx.trace_id, "032x") if ctx.is_valid else None
