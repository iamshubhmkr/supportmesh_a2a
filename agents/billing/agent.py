"""Billing Agent internals: an async ReAct tool-calling LangGraph over the Finance
MCP server, checkpointed, with TWO human-in-the-loop guards on the refund.

The model discovers `find_charges` / `issue_refund` over MCP and decides when to
call them. Before `issue_refund` executes, a guard PAUSES the graph with
LangGraph `interrupt()`:
  1. card verification by the CUSTOMER (always) — resumed by the next A2A turn;
  2. approval by a Finance OPERATOR (amount >= REFUND_APPROVAL_THRESHOLD_INR) —
     resumed from the operator console (`POST /approvals/{context_id}`), while
     the customer's task stays INPUT_REQUIRED ("awaiting Finance approval").
The A2A context_id is the checkpointer thread_id, so both pauses are durable:
with TASK_STORE_BACKEND=redis the checkpointer persists to Redis
(shared/checkpoint.py) and a pause survives a Billing restart.
"""
from __future__ import annotations

import re

from langgraph.types import interrupt

from shared.a2a_common import register_peer
from shared.config import get_settings
from shared.llm_client import LLMResponse, ToolCall, register_mock_policy
from shared.schemas import DelegationResult
from shared.tool_agent import (
    REPORT_TOOL, ToolAgentSpec, ToolBackend, ahandle, build_tool_agent,
    last_tool_result, user_text,
)
from shared import tool_agent
from agents.billing import mcp_server as tools
from agents.billing.card import card as _card

_SYSTEM = (
    "You are the Finance department's billing agent. Investigate the charges on the "
    "order the customer mentions using your tools. A duplicate billing is two "
    "'captured' charges with the same amount on one order. If you find one, refund "
    "the LATER duplicate charge with issue_refund (the system verifies the customer's "
    "card — and, for large amounts, obtains Finance approval — before it executes; if "
    "the tool returns an error such as verification_failed or approval_denied you must "
    "report status 'rejected'). Never refund without evidence from find_charges. "
    "If no order number is present, report 'rejected'. If a tool is unavailable, "
    "report 'failed'. Always finish with report_outcome, summarising the outcome and, "
    "for a refund, the amount, in one or two customer-facing sentences."
)

VERIFY_QUESTION = ("I found a duplicate charge on this order. To process the refund, "
                   "please confirm the last 4 digits of the card used.")


def _verify_before_refund(args: dict, tool_log: list[dict]) -> dict | None:
    """Human-in-the-loop guard on the dangerous tool.

    INTERVIEW NOTE: the model may *decide* to refund, but it cannot refund
    unverified — the guard sits between the decision and the tool. Each pause is
    a real interrupt() over a checkpointer; on resume LangGraph re-runs the node
    and each interrupt() call returns its stored answer in order, so everything
    before them must be idempotent (it's a lookup)."""
    charge_id = args.get("charge_id")
    charge = next((c for e in tool_log
                   if e["name"] == "find_charges" and not e["is_error"]
                   for c in (e["result"] or []) if c.get("charge_id") == charge_id), None)
    if charge is None:
        return {"error": "refund_blocked",
                "reason": "charge_id was not returned by find_charges for this order"}

    # pause 1: the customer proves they hold the card
    answer = interrupt({"question": VERIFY_QUESTION, "audience": "customer"})
    digits = re.search(r"\b(\d{4})\b", str(answer))
    if not digits or digits.group(1) != charge["card_last4"]:
        return {"error": "verification_failed",
                "reason": "the card digits given do not match this charge"}

    # pause 2: above the threshold, a Finance operator approves the payout
    amount = float(charge.get("amount_inr") or 0)
    if amount >= get_settings().refund_approval_threshold_inr:
        decision = interrupt({
            "audience": "operator",
            "question": f"Approve refund of INR {amount:.0f} on charge {charge_id} "
                        f"(card •••• {charge['card_last4']})?",
            "charge_id": charge_id, "amount_inr": amount,
        })
        if not (isinstance(decision, dict) and decision.get("approved")):
            return {"error": "approval_denied",
                    "reason": (decision or {}).get("note") or "Finance declined this refund"}
        args["approved_by"] = decision.get("by", "operator")

    # WHY: the idempotency key must be stable across retries of the same logical
    # refund; a model-chosen key would differ per attempt. One charge = one key.
    args["idempotency_key"] = f"refund-{charge_id}"
    args.pop("approved_by", None)  # not a tool argument; kept out of the MCP call
    return None


_SPEC = ToolAgentSpec(
    agent="billing",
    system=_SYSTEM,
    backend=ToolBackend(tools.mcp, "agents.billing.mcp_server", "billing_mcp_url"),
    guards={"issue_refund": _verify_before_refund},
    artifact_keys={"find_charges": "charges", "issue_refund": "refund"},
)


def _build_graph():
    from shared.checkpoint import durable_checkpointer
    return build_tool_agent(_SPEC, checkpointer=durable_checkpointer("billing:checkpoints"))


_GRAPH = _build_graph()


def reset_state() -> None:
    """Test helper: drop all checkpointed conversations (fresh checkpointer)."""
    global _GRAPH
    _GRAPH = _build_graph()
    tool_agent._AWAITING.pop("billing", None)


async def handle(text: str, context_id: str) -> DelegationResult:
    return await ahandle(_GRAPH, _SPEC, text, context_id)


# ---- Finance operator console (not A2A: Finance's own internal surface) ------
def pending_approvals() -> dict[str, dict]:
    return tool_agent.pending_approvals(_SPEC, _GRAPH)


async def resolve_approval(context_id: str, approved: bool, by: str = "operator",
                           note: str = "") -> DelegationResult:
    return await tool_agent.resolve_approval(_GRAPH, _SPEC, context_id, approved, by, note)


# ---- $0 stand-in for the model's tool decisions (LLM_PROVIDER=mock) ----------
def _detect_duplicate(charges: list[dict]) -> dict | None:
    seen: dict[float, dict] = {}
    for c in (x for x in charges if x.get("status") == "captured"):
        if c["amount_inr"] in seen:
            return c  # second identical-amount captured charge = the duplicate
        seen[c["amount_inr"]] = c
    return None


def _call(name: str, args: dict) -> LLMResponse:
    return LLMResponse(tool_calls=[ToolCall(id=f"mock-{name}", name=name, arguments=args)])


def _report(status: str, summary: str) -> LLMResponse:
    return _call(REPORT_TOOL, {"status": status, "summary": summary})


def _mock_policy(system: str, messages: list[dict], tools_) -> LLMResponse | None:
    """Scripted version of what Bedrock decides: same tools, same trajectory."""
    last = last_tool_result(messages)
    if last is None:
        m = re.search(r"#?(\d{4,})", user_text(messages))
        if not m:
            return _report("rejected", "I couldn't find an order number in that request, "
                                       "so Billing can't act on it.")
        return _call("find_charges", {"order_id": m.group(1)})
    name, result, err = last
    if name == "find_charges":
        if err:
            return _report("failed", "The payments system is temporarily unavailable; "
                                     "please try again shortly.")
        dup = _detect_duplicate(result or [])
        if dup is None:
            return _report("completed", "I checked the charges on this order and found "
                                        "no duplicate billing.")
        return _call("issue_refund", {"charge_id": dup["charge_id"],
                                      "idempotency_key": "model-chosen"})
    if name == "issue_refund":
        if err or not (result or {}).get("ok"):
            reason = (result or {}).get("error")
            if reason == "verification_failed":
                return _report("rejected", "Those digits don't match this charge, so I "
                                           "can't process the refund.")
            if reason == "approval_denied":
                return _report("rejected", "Finance reviewed this refund and declined it; "
                                           "a specialist will follow up with the reason.")
            return _report("failed", "The refund couldn't be processed right now; "
                                     "please try again shortly.")
        charges = next((tr.get("content") for m in messages
                        for tr in (m.get("tool_results") or [])
                        if isinstance(tr.get("content"), list)), [])
        cid = result.get("charge_id")
        amt = next((c["amount_inr"] for c in charges if c.get("charge_id") == cid), "")
        return _report("completed", f"Refunded the duplicate charge {cid} for INR {amt}; "
                                    "you'll see it on your statement within 5-7 days.")
    return None


register_mock_policy("billing", _mock_policy)
register_peer("billing", handle, _card())
