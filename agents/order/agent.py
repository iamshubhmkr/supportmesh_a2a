"""Order Agent internals (LangGraph): parse order id -> track -> describe."""
from __future__ import annotations

import re
from typing import TypedDict

from langgraph.graph import StateGraph, START, END

from shared.a2a_common import register_peer
from shared.config import get_settings
from shared.llm_client import LLMClient
from shared.schemas import DelegationResult
from agents.order import mcp_server as tools
from agents.order.card import card as _card

# stdio -> call the Order MCP server over the real protocol; inproc -> direct.
_MCP_SERVER = "agents.order.mcp_server"


class OState(TypedDict, total=False):
    text: str
    context_id: str
    order_id: str
    info: dict
    result: DelegationResult


def _track_order(order_id: str) -> dict:
    if get_settings().mcp_mode == "stdio":
        from shared import mcp_client
        return mcp_client.call_tool(_MCP_SERVER, "track_order", {"order_id": order_id})
    return tools.track_order_impl(order_id)


def parse_order(state: OState) -> OState:
    m = re.search(r"#?(\d{4,})", state["text"])
    return {"order_id": m.group(1) if m else ""}


def track(state: OState) -> OState:
    if not state.get("order_id"):
        return {"result": DelegationResult(
            agent="order", state="rejected",
            text="No order number found, so Logistics can't look anything up.")}
    # WHY: the carrier lookup is an idempotent read, so retry it with jitter before
    # giving up — a transient carrier blip shouldn't fail the customer's request.
    from shared.resilience import retry
    oid = state["order_id"]
    try:
        info = retry(lambda: _track_order(oid),
                     attempts=get_settings().tool_retry_attempts)
    except Exception as e:
        return {"result": DelegationResult(
            agent="order", state="failed",
            text=f"The carrier system is temporarily unavailable ({e}). Please retry shortly.")}
    if info.get("error"):
        return {"result": DelegationResult(
            agent="order", state="completed",
            text=f"I couldn't find order #{state['order_id']} in our system.")}

    llm = LLMClient(agent="order", session=state.get("context_id"))
    status = info["status"]
    facts = (f"Order {info['order_id']} ({info['item']}) status={status}, "
             f"carrier={info.get('carrier')}, tracking={info.get('tracking')}, eta={info.get('eta')}.")
    note = "Not yet handed to the carrier." if status == "packed" else ""
    summary = llm.complete(
        system="Summarize an order's shipping status for a customer in 1-2 sentences.",
        messages=[{"role": "user", "text": facts + " " + note}],
        tier="fast",
    )
    return {"info": info, "result": DelegationResult(
        agent="order", state="completed", text=summary, artifact={"order": info})}


def _build_graph():
    g = StateGraph(OState)
    g.add_node("parse_order", parse_order)
    g.add_node("track", track)
    g.add_edge(START, "parse_order")
    g.add_edge("parse_order", "track")
    g.add_edge("track", END)
    return g.compile()


_GRAPH = _build_graph()


async def handle(text: str, context_id: str) -> DelegationResult:
    return _GRAPH.invoke({"text": text, "context_id": context_id})["result"]


register_peer("order", handle, _card())
