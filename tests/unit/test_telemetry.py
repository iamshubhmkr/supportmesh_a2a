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


def test_log_lines_carry_agent_and_trace_id(capsys):
    """Coding standard: every log line carries agent + trace_id (+ span_id)."""
    import json
    import os
    import structlog
    from opentelemetry.sdk.trace import TracerProvider
    import shared.telemetry as tel

    os.environ["LOG_FORMAT"] = "json"
    try:
        tel.configure_logging("billing-agent")
        tracer = TracerProvider().get_tracer("t")
        with tracer.start_as_current_span("op"):
            structlog.get_logger("x").info("hello", task_id="t1")
    finally:
        os.environ.pop("LOG_FORMAT", None)
        tel.configure_logging("test")
    line = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert line["agent"] == "billing-agent" and line["event"] == "hello"
    assert len(line["trace_id"]) == 32 and len(line["span_id"]) == 16
