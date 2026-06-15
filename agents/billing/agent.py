"""Billing Agent internals built with a real LangGraph StateGraph.

Flow:  parse_order -> find_charges -> [duplicate? -> require verification]
                                   -> verify -> refund -> summarize

Negotiation: if a duplicate charge is found and the customer hasn't provided
the card's last 4 digits yet, the graph stops in 'input_required' and asks.
When the customer replies with the digits, the same handler resumes and refunds.

State is kept per context_id in a process-local dict (this agent's OWN memory —
not shared with any other agent). In production this is Redis-backed.
"""
from __future__ import annotations

import re
import uuid
from typing import TypedDict

from langgraph.graph import StateGraph, START, END

from shared.a2a_common import register_peer
from shared.config import get_settings
from shared.llm_client import LLMClient
from shared.schemas import DelegationResult
from agents.billing import mcp_server as tools
from agents.billing.card import card as _card

# Billing's private conversation memory (per customer context).
_MEM: dict[str, dict] = {}


class BState(TypedDict, total=False):
    text: str
    context_id: str
    order_id: str
    charges: list[dict]
    duplicate: dict | None
    last4: str | None
    result: DelegationResult


# ---- MCP tool access (respects mcp_mode) ------------------------------------
# stdio -> call the Billing MCP server over the real protocol; inproc -> direct.
_MCP_SERVER = "agents.billing.mcp_server"


def _find_charges(order_id: str) -> list[dict]:
    if get_settings().mcp_mode == "stdio":
        from shared import mcp_client
        return mcp_client.call_tool(_MCP_SERVER, "find_charges", {"order_id": order_id})
    return tools.find_charges_impl(order_id)


def _issue_refund(charge_id: str) -> dict:
    key = str(uuid.uuid4())
    if get_settings().mcp_mode == "stdio":
        from shared import mcp_client
        return mcp_client.call_tool(
            _MCP_SERVER, "issue_refund", {"charge_id": charge_id, "idempotency_key": key})
    return tools.issue_refund_impl(charge_id, idempotency_key=key)


# ---- graph nodes ------------------------------------------------------------
def parse_order(state: BState) -> BState:
    if state.get("order_id"):
        return {}  # WHY: never overwrite a carried order id (card digits look like one)
    m = re.search(r"#?(\d{4,})", state["text"])
    return {"order_id": m.group(1) if m else ""}


def find_charges(state: BState) -> BState:
    if not state.get("order_id"):
        return {"charges": []}
    charges = _find_charges(state["order_id"])
    captured = [c for c in charges if c["status"] == "captured"]
    dup = None
    seen: dict[float, dict] = {}
    for c in captured:
        if c["amount_inr"] in seen:
            dup = c  # second identical-amount charge = the duplicate
            break
        seen[c["amount_inr"]] = c
    return {"charges": charges, "duplicate": dup}


def decide(state: BState) -> str:
    if not state.get("order_id"):
        return "reject"
    if state.get("duplicate") is None:
        return "no_dup"
    # duplicate present -> need verification before refunding
    return "refund" if state.get("last4") else "ask"


def ask_verification(state: BState) -> BState:
    return {"result": DelegationResult(
        agent="billing", state="input_required",
        text=("I found a duplicate charge on this order. To process the refund, "
              "please confirm the last 4 digits of the card used."),
    )}


def refund(state: BState) -> BState:
    dup = state["duplicate"]
    # verify last4 matches the charge
    if state.get("last4") and state["last4"] != dup["card_last4"]:
        return {"result": DelegationResult(
            agent="billing", state="input_required",
            text="Those digits don't match this charge. Please re-check the last 4 digits.",
        )}
    res = _issue_refund(dup["charge_id"])
    llm = LLMClient(agent="billing")
    summary = llm.complete(
        system="Summarize a refund outcome for a customer in one sentence.",
        messages=[{"role": "user", "text": f"Refunded charge {dup['charge_id']} "
                                            f"for INR {dup['amount_inr']}."}],
        tier="fast",
    )
    return {"result": DelegationResult(
        agent="billing", state="completed", text=summary,
        artifact={"refund": res, "amount_inr": dup["amount_inr"]},
    )}


def no_duplicate(state: BState) -> BState:
    return {"result": DelegationResult(
        agent="billing", state="completed",
        text="I checked the charges on this order and found no duplicate billing.",
        artifact={"charges": state.get("charges", [])},
    )}


def reject(state: BState) -> BState:
    return {"result": DelegationResult(
        agent="billing", state="rejected",
        text="I couldn't find an order number in that request, so Billing can't act on it.",
    )}


def _build_graph():
    g = StateGraph(BState)
    g.add_node("parse_order", parse_order)
    g.add_node("find_charges", find_charges)
    g.add_node("ask", ask_verification)
    g.add_node("refund", refund)
    g.add_node("no_dup", no_duplicate)
    g.add_node("reject", reject)
    g.add_edge(START, "parse_order")
    g.add_edge("parse_order", "find_charges")
    g.add_conditional_edges("find_charges", decide,
                            {"ask": "ask", "refund": "refund",
                             "no_dup": "no_dup", "reject": "reject"})
    for n in ("ask", "refund", "no_dup", "reject"):
        g.add_edge(n, END)
    return g.compile()


_GRAPH = _build_graph()


async def handle(text: str, context_id: str) -> DelegationResult:
    mem = _MEM.setdefault(context_id, {})
    order_id = mem.get("order_id")
    last4 = mem.get("last4")
    digits = re.search(r"\b(\d{4})\b", text)

    init: BState = {"text": text, "context_id": context_id}
    if mem.get("awaiting_verification"):
        # This turn is a verification reply: keep the known order, use the digits.
        if digits:
            last4 = digits.group(1)
        if order_id:
            init["order_id"] = order_id  # parse_order will not overwrite this
    init["last4"] = last4

    out = _GRAPH.invoke(init)
    result: DelegationResult = out["result"]

    # persist what we learned for a possible resume
    mem["order_id"] = out.get("order_id") or order_id
    mem["awaiting_verification"] = (result.state == "input_required")
    if last4:
        mem["last4"] = last4
    return result


register_peer("billing", handle, _card())
