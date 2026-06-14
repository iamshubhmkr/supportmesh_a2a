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


def init_tracing(service_name: str) -> None:
    global _TRACER
    s = get_settings()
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
