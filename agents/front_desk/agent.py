"""Front Desk Agent: owns the customer conversation and orchestrates peers.

LangGraph flow: classify -> route (match cards) -> delegate (parallel A2A) ->
collate. If any specialist returns input_required, Front Desk surfaces that
question to the customer and remembers which peer is waiting, so the next
customer turn is routed straight back to it (resume).

Transport: a2a_mode=inproc calls peers via the local registry; a2a_mode=http
calls them over real A2A. Front Desk has NO MCP tools of its own — it only
delegates. That's the horizontal axis.
"""
from __future__ import annotations

import asyncio
import json
from typing import TypedDict

from shared.config import get_settings
from shared.llm_client import LLMClient
from shared.schemas import DelegationResult
from shared.a2a_common import get_peer, call_peer_http
from agents.front_desk.discovery import peer_tags

# Front Desk's own conversation memory (per customer context).
_MEM: dict[str, dict] = {}


class FState(TypedDict, total=False):
    text: str
    context_id: str
    departments: list[str]
    results: list[DelegationResult]
    reply: str
    waiting_on: str | None


# ---- delegation (dual transport) -------------------------------------------
async def _delegate(dept: str, text: str, context_id: str) -> DelegationResult:
    s = get_settings()
    if s.a2a_mode == "http":
        url = {"billing": s.billing_url, "order": s.order_url,
               "knowledge": s.knowledge_url}[dept]
        res = await call_peer_http(url, text, context_id)
        # WHY: call_peer_http labels the result with the peer URL; normalize to the
        # department name so collate()/resume can key on it (the resume path looks
        # up `waiting_on` in the dept->url map above).
        res.agent = dept
        return res
    handler = get_peer(dept)
    if handler is None:
        return DelegationResult(agent=dept, state="failed", text=f"{dept} unavailable")
    try:
        return await asyncio.wait_for(handler(text, context_id), timeout=20.0)
    except asyncio.TimeoutError:
        # graceful degradation — a dead/slow peer doesn't hang the whole reply
        return DelegationResult(agent=dept, state="failed",
                                text=f"{dept} did not respond in time")


def classify(state: FState) -> FState:
    """Map the customer's message to departments using LLM + card tags."""
    llm = LLMClient(agent="front_desk")
    available = peer_tags()
    raw = llm.complete(
        system=("Classify which departments a support message needs. Respond as JSON "
                '{"departments": [..]} using only: billing, order, knowledge.'),
        messages=[{"role": "user", "text": state["text"]}],
        tier="fast",
    )
    try:
        depts = json.loads(raw).get("departments", [])
    except Exception:
        depts = []
    # keep only departments we can actually reach (discovered via cards)
    depts = [d for d in depts if d in available] or ["knowledge"]
    return {"departments": depts}


async def delegate(state: FState) -> FState:
    """Fan out to all needed departments in PARALLEL, then collect results."""
    tasks = [_delegate(d, state["text"], state["context_id"]) for d in state["departments"]]
    results = await asyncio.gather(*tasks)
    return {"results": list(results)}


def collate(state: FState) -> FState:
    """Merge specialist outputs into one customer-facing reply. If any peer needs
    input, ask the customer that question and mark who we're waiting on."""
    results = state["results"]
    waiting = next((r for r in results if r.state == "input_required"), None)
    if waiting is not None:
        return {"reply": waiting.text, "waiting_on": waiting.agent}

    llm = LLMClient(agent="front_desk")
    bundle = "\n".join(f"- {r.agent}: {r.text}" for r in results if r.text)
    reply = llm.complete(
        system="Synthesize a single empathetic support reply (final reply) from these "
               "department findings. Be concise and concrete.",
        messages=[{"role": "user", "text": bundle}],
        tier="reasoning",  # the one place we pay for Sonnet — merging matters
    )
    return {"reply": reply, "waiting_on": None}


def _build_graph():
    # LangGraph with an async node; compiled graph supports ainvoke.
    from langgraph.graph import StateGraph, START, END
    g = StateGraph(FState)
    g.add_node("classify", classify)
    g.add_node("delegate", delegate)
    g.add_node("collate", collate)
    g.add_edge(START, "classify")
    g.add_edge("classify", "delegate")
    g.add_edge("delegate", "collate")
    g.add_edge("collate", END)
    return g.compile()


_GRAPH = _build_graph()


async def handle_customer(text: str, context_id: str) -> dict:
    """Entry point for the UI / customer-facing A2A server."""
    mem = _MEM.setdefault(context_id, {})

    # Resume: if a peer was waiting for input, route this turn straight to it.
    if mem.get("waiting_on"):
        dept = mem["waiting_on"]
        result = await _delegate(dept, text, context_id)
        if result.state == "input_required":
            mem["waiting_on"] = dept
            return {"reply": result.text, "waiting_on": dept}
        mem["waiting_on"] = None
        return {"reply": result.text, "results": [result.model_dump()]}

    out = await _GRAPH.ainvoke({"text": text, "context_id": context_id})
    mem["waiting_on"] = out.get("waiting_on")
    return {
        "reply": out["reply"],
        "departments": out.get("departments", []),
        "results": [r.model_dump() for r in out.get("results", [])],
        "waiting_on": out.get("waiting_on"),
    }


# A2A handler wrapper so Front Desk can itself be an A2A server.
async def handle(text: str, context_id: str) -> DelegationResult:
    out = await handle_customer(text, context_id)
    state = "input_required" if out.get("waiting_on") else "completed"
    return DelegationResult(agent="front_desk", state=state, text=out["reply"])
