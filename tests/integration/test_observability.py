"""Observability: LLM and MCP calls emit spans with the right attributes, and
Front Desk reports cost-per-resolution. Spans are captured in-memory (no collector).
"""
import pytest


@pytest.fixture
def spans():
    """Point telemetry at an in-memory span exporter for the duration of a test."""
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    import shared.telemetry as tel

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    prev = tel._TRACER
    tel._TRACER = provider.get_tracer("test")
    try:
        yield exporter
    finally:
        tel._TRACER = prev


def test_llm_call_emits_genai_span(spans):
    from shared.llm_client import LLMClient

    LLMClient(agent="knowledge").complete(
        system="answer the question", messages=[{"role": "user", "text": "hi"}])

    llm = [s for s in spans.get_finished_spans() if s.name == "llm.complete"]
    assert llm, "expected an llm.complete span"
    attrs = dict(llm[0].attributes)
    assert attrs["gen_ai.system"] == "mock"
    assert "gen_ai.request.model" in attrs
    assert attrs["supportmesh.agent"] == "knowledge"
    assert "gen_ai.usage.input_tokens" in attrs
    assert "supportmesh.cost_usd" in attrs


def test_mcp_call_emits_span(spans):
    from shared import mcp_client

    mcp_client.call_tool("agents.billing.mcp_server", "find_charges", {"order_id": "4521"})

    mcp = [s for s in spans.get_finished_spans() if s.name == "mcp.call_tool"]
    assert mcp, "expected an mcp.call_tool span"
    attrs = dict(mcp[0].attributes)
    assert attrs["mcp.tool"] == "find_charges"
    assert attrs["mcp.transport"] == "stdio"


@pytest.mark.asyncio
async def test_cost_per_resolution_present():
    import agents.front_desk.main  # noqa: F401
    from agents.front_desk.agent import handle_customer

    res = await handle_customer("what is your return policy?", "obs-ctx")
    assert not res.get("waiting_on")
    assert "cost_usd" in res            # metric is wired
    assert res["cost_usd"] == 0.0       # mock is free, so the conversation cost $0
