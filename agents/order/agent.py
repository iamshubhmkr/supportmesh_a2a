"""Order Agent internals: a ReAct tool-calling LangGraph over the Logistics MCP
server. The model discovers `track_order` over MCP and decides to call it; the
carrier lookup is annotated readOnlyHint, so the loop retries it with jitter on
a transient blip and reports 'failed' cleanly when it stays down."""
from __future__ import annotations

import re

from shared.a2a_common import register_peer
from shared.llm_client import LLMResponse, ToolCall, register_mock_policy
from shared.schemas import DelegationResult
from shared.tool_agent import (
    REPORT_TOOL, ToolAgentSpec, ToolBackend, ahandle, build_tool_agent,
    last_tool_result, user_text,
)
from agents.order import mcp_server as tools
from agents.order.card import card as _card

_SYSTEM = (
    "You are the Logistics department's order agent. Look up the order the customer "
    "mentions with your tools and report its shipping status, carrier, tracking number "
    "and ETA in one or two customer-facing sentences (mention the item). If the status "
    "is 'packed', say it has not yet been handed to the carrier. If no order number is "
    "present, report 'rejected'. If the lookup keeps failing, report 'failed' and say the "
    "carrier system is temporarily unavailable. Always finish with report_outcome."
)

_SPEC = ToolAgentSpec(
    agent="order",
    system=_SYSTEM,
    backend=ToolBackend(tools.mcp, "agents.order.mcp_server", "order_mcp_url"),
    artifact_keys={"track_order": "order"},
)

_GRAPH = build_tool_agent(_SPEC)  # stateless: no pause, so no checkpointer


async def handle(text: str, context_id: str) -> DelegationResult:
    return await ahandle(_GRAPH, _SPEC, text, context_id)


# ---- $0 stand-in for the model's tool decisions (LLM_PROVIDER=mock) ----------
def _call(name: str, args: dict) -> LLMResponse:
    return LLMResponse(tool_calls=[ToolCall(id=f"mock-{name}", name=name, arguments=args)])


def _report(status: str, summary: str) -> LLMResponse:
    return _call(REPORT_TOOL, {"status": status, "summary": summary})


def _mock_policy(system: str, messages: list[dict], tools_) -> LLMResponse | None:
    last = last_tool_result(messages)
    if last is None:
        m = re.search(r"#?(\d{4,})", user_text(messages))
        if not m:
            return _report("rejected", "No order number found, so Logistics can't look "
                                       "anything up.")
        return _call("track_order", {"order_id": m.group(1)})
    name, info, err = last
    if name != "track_order":
        return None
    if err:
        return _report("failed", "The carrier system is temporarily unavailable, so I "
                                 "can't fetch the shipment status right now. Please retry shortly.")
    if info.get("error"):
        return _report("completed", f"I couldn't find order #{info.get('order_id')} in our system.")
    status = info["status"]
    note = " It has not yet been handed to the carrier." if status == "packed" else ""
    eta = f", ETA {info['eta']}" if info.get("eta") else ""
    trk = f", tracking {info['tracking']}" if info.get("tracking") else ""
    return _report("completed", f"Order {info['order_id']} ({info['item']}) is {status} "
                                f"via {info.get('carrier')}{trk}{eta}.{note}")


register_mock_policy("order", _mock_policy)
register_peer("order", handle, _card())
