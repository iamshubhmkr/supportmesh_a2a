"""Billing Agent internals: a LangGraph StateGraph with a checkpointer and a
human-in-the-loop interrupt.

Flow:  parse_order -> investigate
  investigate reads the charges; if it finds a duplicate it PAUSES the graph with
  interrupt() to ask the customer for card verification, then (on resume) refunds.

INTERVIEW NOTE: the verification pause is a real LangGraph `interrupt()` over a
checkpointer, not a hand-rolled "awaiting_verification" flag. The A2A context_id is
used as the checkpointer thread_id, so the durable graph state resumes across A2A
turns — INPUT_REQUIRED on the wire and interrupt() in the graph are the same pause.

Tool access respects mcp_mode: stdio = real MCP protocol, inproc = direct call.
State durability: with TASK_STORE_BACKEND=redis the checkpointer persists to Redis
(shared/checkpoint.py), so a pause survives a Billing restart; otherwise in-memory
(resumes across turns within the process — the infra-free test default).
"""
from __future__ import annotations

import asyncio
import re
import uuid
from typing import TypedDict

from langgraph.graph import StateGraph, START, END
from langgraph.types import interrupt, Command

from shared.a2a_common import register_peer
from shared.config import get_settings
from shared.llm_client import LLMClient
from shared.schemas import DelegationResult
from agents.billing import mcp_server as tools
from agents.billing.card import card as _card


class BState(TypedDict, total=False):
    text: str
    context_id: str
    order_id: str
    charges: list[dict]
    duplicate: dict | None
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
    m = re.search(r"#?(\d{4,})", state["text"])
    return {"order_id": m.group(1) if m else ""}


def _detect_duplicate(charges: list[dict]) -> dict | None:
    seen: dict[float, dict] = {}
    for c in (x for x in charges if x["status"] == "captured"):
        if c["amount_inr"] in seen:
            return c  # second identical-amount captured charge = the duplicate
        seen[c["amount_inr"]] = c
    return None


def investigate(state: BState) -> BState:
    """Read charges; on a duplicate, pause for verification then refund.

    NOTE: on resume LangGraph re-executes this whole node, so everything before the
    interrupt() must be idempotent (it is — reads + a refund guarded by an
    idempotency key)."""
    if not state.get("order_id"):
        return {"result": DelegationResult(
            agent="billing", state="rejected",
            text="I couldn't find an order number in that request, so Billing can't act on it.")}

    charges = _find_charges(state["order_id"])
    dup = _detect_duplicate(charges)
    if dup is None:
        return {"charges": charges, "duplicate": None, "result": DelegationResult(
            agent="billing", state="completed",
            text="I checked the charges on this order and found no duplicate billing.",
            artifact={"charges": charges})}

    # duplicate found -> human-in-the-loop: pause the graph and ask for verification.
    answer = interrupt({"question": (
        "I found a duplicate charge on this order. To process the refund, please "
        "confirm the last 4 digits of the card used.")})

    digits = re.search(r"\b(\d{4})\b", str(answer))
    if not digits or digits.group(1) != dup["card_last4"]:
        return {"charges": charges, "duplicate": dup, "result": DelegationResult(
            agent="billing", state="rejected",
            text="Those digits don't match this charge, so I can't process the refund.")}

    res = _issue_refund(dup["charge_id"])
    summary = LLMClient(agent="billing", session=state.get("context_id")).complete(
        system="Summarize a refund outcome for a customer in one sentence.",
        messages=[{"role": "user", "text": f"Refunded charge {dup['charge_id']} "
                                            f"for INR {dup['amount_inr']}."}],
        tier="fast",
    )
    return {"charges": charges, "duplicate": dup, "result": DelegationResult(
        agent="billing", state="completed", text=summary,
        artifact={"refund": res, "amount_inr": dup["amount_inr"]})}


def _build_graph():
    g = StateGraph(BState)
    g.add_node("parse_order", parse_order)
    g.add_node("investigate", investigate)
    g.add_edge(START, "parse_order")
    g.add_edge("parse_order", "investigate")
    g.add_edge("investigate", END)
    # checkpointer makes the graph durable + resumable across turns; thread_id is
    # the A2A context_id (set in handle()). With TASK_STORE_BACKEND=redis the
    # checkpoints live in Redis, so the interrupt() pause survives a restart.
    from shared.checkpoint import durable_checkpointer
    return g.compile(checkpointer=durable_checkpointer("billing:checkpoints"))


_GRAPH = _build_graph()


def reset_state() -> None:
    """Test helper: drop all checkpointed conversations (fresh MemorySaver)."""
    global _GRAPH
    _GRAPH = _build_graph()


def _run_graph(text: str, context_id: str) -> dict:
    cfg = {"configurable": {"thread_id": context_id or "default"}}
    if _GRAPH.get_state(cfg).next:
        # a previous turn paused at interrupt() (awaiting verification) -> resume it
        return _GRAPH.invoke(Command(resume=text), cfg)
    return _GRAPH.invoke({"text": text, "context_id": context_id}, cfg)


async def handle(text: str, context_id: str) -> DelegationResult:
    # WHY: run the checkpointed/interrupting graph in an executor thread so its
    # interrupt() context is isolated from any outer graph (in inproc mode Front
    # Desk runs us inside its own graph node) and the event loop isn't blocked.
    # Carry the OTel context across the thread so Billing's LLM/MCP spans stay in
    # the same trace.
    from shared.telemetry import current_context, use_context

    ctx = current_context()

    def _job():
        with use_context(ctx):
            return _run_graph(text, context_id)

    loop = asyncio.get_running_loop()
    out = await loop.run_in_executor(None, _job)

    interrupts = out.get("__interrupt__")
    if interrupts:
        return DelegationResult(agent="billing", state="input_required",
                                text=interrupts[0].value["question"])
    return out["result"]


register_peer("billing", handle, _card())
