"""OpenTelemetry bootstrap + W3C trace-context helpers.

Safe to call with no collector configured: it installs a tracer provider that
simply does nothing useful but never errors, so agents can wrap spans
unconditionally. When OTEL_EXPORTER_OTLP_ENDPOINT is set (docker compose),
spans are exported to Jaeger.

INTERVIEW NOTE: the point is trace-context *propagation* across A2A HTTP hops —
inject headers on the client, extract on the server — so one trace_id follows a
customer issue through all four services.
"""
from __future__ import annotations

from contextlib import contextmanager

from shared.config import get_settings

_TRACER = None


def configure_logging(service_name: str) -> None:
    """structlog: every line carries agent (service), trace_id and span_id.

    WHY: the coding standard says so, and it's what makes a log line jump to its
    Jaeger trace. LOG_FORMAT=json (compose) for machines; console for a terminal."""
    import logging
    import os
    import structlog

    def add_trace(_logger, _method, event: dict) -> dict:
        event.setdefault("agent", service_name)
        try:
            from opentelemetry import trace
            ctx = trace.get_current_span().get_span_context()
            if ctx and ctx.is_valid:
                event["trace_id"] = format(ctx.trace_id, "032x")
                event["span_id"] = format(ctx.span_id, "016x")
        except Exception:
            pass
        return event

    renderer = (structlog.processors.JSONRenderer() if os.getenv("LOG_FORMAT", "") == "json"
                else structlog.dev.ConsoleRenderer())
    structlog.configure(
        processors=[structlog.contextvars.merge_contextvars, add_trace,
                    structlog.processors.add_log_level,
                    structlog.processors.TimeStamper(fmt="iso"), renderer],
        wrapper_class=structlog.make_filtering_bound_logger(logging.INFO),
        cache_logger_on_first_use=False,
    )


def init_tracing(service_name: str) -> None:
    global _TRACER
    s = get_settings()
    configure_logging(service_name)
    try:
        from opentelemetry import trace
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor

        provider = TracerProvider(resource=Resource.create({"service.name": service_name}))
        if s.otel_exporter_otlp_endpoint:
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
            provider.add_span_processor(
                BatchSpanProcessor(OTLPSpanExporter(endpoint=s.otel_exporter_otlp_endpoint))
            )
        # Langfuse ingests OTel GenAI spans directly — export to it too when
        # configured (no langfuse SDK; the llm.complete spans carry gen_ai.* attrs).
        if s.langfuse_host and s.langfuse_public_key and s.langfuse_secret_key:
            import base64
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
            auth = base64.b64encode(
                f"{s.langfuse_public_key}:{s.langfuse_secret_key}".encode()).decode()
            provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(
                endpoint=f"{s.langfuse_host.rstrip('/')}/api/public/otel/v1/traces",
                headers={"Authorization": f"Basic {auth}"},
            )))
        trace.set_tracer_provider(provider)
        _TRACER = trace.get_tracer(service_name)
    except Exception:
        _TRACER = None  # tracing is best-effort; never block the request path


@contextmanager
def span(name: str, **attrs):
    if _TRACER is None:
        yield None
        return
    with _TRACER.start_as_current_span(name) as sp:
        for k, v in attrs.items():
            try:
                sp.set_attribute(k, v)
            except Exception:
                pass
        yield sp


def inject_headers(headers: dict) -> dict:
    """Inject current trace context into outbound HTTP headers."""
    try:
        from opentelemetry.propagate import inject
        inject(headers)
    except Exception:
        pass
    return headers


def extract_context(headers: dict):
    """Extract trace context from inbound HTTP headers (returns a Context)."""
    try:
        from opentelemetry.propagate import extract
        return extract(headers)
    except Exception:
        return None


def current_context():
    """Snapshot the active OTel context (to carry across a thread boundary)."""
    try:
        from opentelemetry import context as _ctx
        return _ctx.get_current()
    except Exception:
        return None


@contextmanager
def use_context(ctx):
    """Attach a previously-snapshotted OTel context for the duration of the block.

    WHY: work that runs in a worker thread (Billing's graph, the MCP client) starts
    with a fresh context, so its spans would be orphaned. Re-attaching the captured
    context keeps them in the same trace. No-op without OpenTelemetry / ctx."""
    if ctx is None:
        yield
        return
    try:
        from opentelemetry import context as _ctx
        token = _ctx.attach(ctx)
        try:
            yield
        finally:
            _ctx.detach(token)
    except Exception:
        yield


@contextmanager
def use_incoming_context(headers):
    """Attach the trace context carried in inbound request headers for the duration
    of the block, so spans created here join the *caller's* trace. This is the
    server half of W3C trace-context propagation; the client half is inject_headers.
    No-op if OpenTelemetry isn't installed."""
    try:
        from opentelemetry import context as _ctx
        from opentelemetry.propagate import extract
        token = _ctx.attach(extract(dict(headers)))
        try:
            yield
        finally:
            _ctx.detach(token)
    except Exception:
        yield
