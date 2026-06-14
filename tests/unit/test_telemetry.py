"""W3C trace-context propagation.

The client half (inject_headers) and the server half (use_incoming_context =
extract + attach) must carry ONE trace_id across an A2A hop, so a customer issue
is a single trace through all four services.
"""
from shared import telemetry as tel


def _current_trace_id() -> int:
    from opentelemetry import trace
    return trace.get_current_span().get_span_context().trace_id


def test_trace_context_propagates_across_inject_extract():
    tel.init_tracing("trace-test")  # ensure a real tracer provider + _TRACER

    headers: dict = {}
    with tel.span("client-call"):
        tel.inject_headers(headers)
        parent_tid = _current_trace_id()

    assert "traceparent" in headers     # client stamped the trace onto the request
    assert parent_tid != 0

    # server receives the headers, attaches the caller's context, and its span
    # joins the same trace
    with tel.use_incoming_context(headers):
        with tel.span("server-handle"):
            child_tid = _current_trace_id()

    assert child_tid == parent_tid
