"""Tool use + structured output through the shared LLM chokepoint ($0: mock
provider, and a stubbed boto3 for the Converse wire-format adapters)."""
from __future__ import annotations

from pydantic import BaseModel

import shared.llm_client as lc
from shared.llm_client import (
    LLMClient, LLMResponse, StructuredOutputError, ToolCall, ToolSpec,
    register_mock_policy, tool_result_message,
)


class Routing(BaseModel):
    """Departments that should handle the message."""
    departments: list[str]


FIND = ToolSpec(name="find_charges", description="List charges",
                input_schema={"type": "object", "properties": {"order_id": {"type": "string"}},
                              "required": ["order_id"]})


def test_structured_output_validates_into_model():
    c = LLMClient(agent="t")
    out = c.complete_structured(
        system='Route this. Departments: {"billing": ["refund"], "order": ["ship"]}',
        messages=[{"role": "user", "text": "refund me and where is my shipment"}],
        schema=Routing)
    assert isinstance(out, Routing)
    assert set(out.departments) == {"billing", "order"}


def test_structured_output_raises_after_retry(monkeypatch):
    class Strict(BaseModel):
        must_have: int

    c = LLMClient(agent="t")
    with __import__("pytest").raises(StructuredOutputError):
        c.complete_structured(system="anything", messages=[{"role": "user", "text": "x"}],
                              schema=Strict)


def test_mock_policy_drives_tool_calls():
    def policy(system, messages, tools):
        if messages[-1].get("tool_results"):
            return LLMResponse(text="done")
        return LLMResponse(tool_calls=[ToolCall(id="1", name="find_charges",
                                                arguments={"order_id": "4521"})])
    register_mock_policy("policy_agent", policy)
    c = LLMClient(agent="policy_agent")
    msgs = [{"role": "user", "text": "charged twice on #4521"}]
    r1 = c.complete_with_tools(system="s", messages=msgs, tools=[FIND])
    assert r1.stop_reason == "tool_use" and r1.tool_calls[0].name == "find_charges"
    msgs += [r1.as_message(), tool_result_message([{"id": "1", "content": [{"x": 1}]}])]
    r2 = c.complete_with_tools(system="s", messages=msgs, tools=[FIND])
    assert r2.text == "done" and not r2.tool_calls
    assert c.costs.report()["policy_agent"].calls == 2  # tool turns are metered too


def test_tool_turns_are_not_cached_by_default(monkeypatch):
    import fakeredis
    fake = fakeredis.FakeStrictRedis()
    c = LLMClient(agent="t", redis_client=fake)
    c.complete_with_tools(system="s", messages=[{"role": "user", "text": "x"}], tools=[FIND],
                          tool_choice="any")
    assert not fake.keys("llm:*")
    c.complete(system="s", messages=[{"role": "user", "text": "x"}])
    assert fake.keys("llm:*")


def test_converse_wire_format_roundtrip():
    """The private adapters must produce exactly what bedrock-runtime Converse
    expects (toolConfig / toolUse / toolResult blocks) and parse its reply."""
    msgs = [
        {"role": "user", "text": "hi"},
        {"role": "assistant", "text": "", "tool_calls": [{"id": "t1", "name": "find_charges",
                                                          "arguments": {"order_id": "1"}}]},
        {"role": "user", "text": "", "tool_results": [{"id": "t1", "content": {"ok": True}},
                                                      {"id": "t1", "content": "oops",
                                                       "is_error": True}]},
    ]
    wire = lc._to_converse_messages(msgs)
    assert wire[1]["content"][0]["toolUse"] == {"toolUseId": "t1", "name": "find_charges",
                                                 "input": {"order_id": "1"}}
    tr = wire[2]["content"]
    assert tr[0]["toolResult"]["content"] == [{"json": {"ok": True}}]
    assert tr[1]["toolResult"]["status"] == "error"

    cfg = lc._to_tool_config([FIND], {"name": "find_charges"})
    assert cfg["tools"][0]["toolSpec"]["inputSchema"]["json"] == FIND.input_schema
    assert cfg["toolChoice"] == {"tool": {"name": "find_charges"}}
    assert lc._to_tool_config([FIND], "any")["toolChoice"] == {"any": {}}

    parsed = lc._from_converse_response({
        "output": {"message": {"content": [{"text": "checking"},
                                           {"toolUse": {"toolUseId": "u9", "name": "find_charges",
                                                        "input": {"order_id": "4521"}}}]}},
        "stopReason": "tool_use", "usage": {"inputTokens": 12, "outputTokens": 7},
    })
    assert parsed.text == "checking" and parsed.tool_calls[0].id == "u9"
    assert parsed.stop_reason == "tool_use" and parsed.input_tokens == 12


def test_bedrock_path_sends_tool_config(monkeypatch):
    """With a stubbed boto3 client, the tool schemas reach Converse and the
    budget estimate includes them (stubbed = still $0)."""
    from shared.config import get_settings
    seen: dict = {}

    class FakeBedrock:
        def converse(self, **kw):
            seen.update(kw)
            return {"output": {"message": {"content": [
                {"toolUse": {"toolUseId": "u1", "name": "find_charges", "input": {"order_id": "4521"}}}
            ]}}, "stopReason": "tool_use", "usage": {"inputTokens": 5, "outputTokens": 3}}

    from shared.costs import CostTracker
    c = LLMClient(agent="t", cost_tracker=CostTracker())
    c._bedrock = FakeBedrock()
    monkeypatch.setattr(get_settings(), "llm_provider", "bedrock")
    r = c.complete_with_tools(system="s", messages=[{"role": "user", "text": "#4521"}],
                              tools=[FIND])
    assert "toolConfig" in seen and seen["toolConfig"]["toolChoice"] == {"auto": {}}
    assert r.tool_calls[0].arguments == {"order_id": "4521"}
    assert c.costs.report()["t"].usd > 0
