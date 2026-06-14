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
from agents.front_desk.discovery import peer_index, capability_catalog

# Front Desk's own conversation memory (per customer context).
_MEM: dict[str, dict] = {}


class FState(TypedDict, total=False):
    text: str
    context_id: str
    departments: list[str]
    results: list[DelegationResult]
    reply: str
    waiting_on: str | None
    prior_results: list[dict]   # completed peers carried across an input_required pause


# ---- delegation (dual transport) -------------------------------------------
async def _delegate(dept: str, text: str, context_id: str) -> DelegationResult:
    s = get_settings()
    if s.a2a_mode == "http":
        # WHY: endpoint comes from config-driven discovery, not a hardcoded map, so
        # a new department is reachable just by adding it to EXTRA_PEERS.
        url = s.peer_endpoints().get(dept)
        if not url:
            return DelegationResult(agent=dept, state="failed", text=f"{dept} unavailable")
        res = await call_peer_http(url, text, context_id)
        # call_peer_http labels the result with the peer URL; normalize to the
        # department name so collate()/resume can key on it.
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
    """Route the message to departments by matching it against discovered card tags.

    The capability catalog is built from whatever cards are reachable — Front Desk
    has no built-in knowledge of which department does what. Add a peer's card and
    it becomes routable here with no code change. (Demo this in interviews.)
    """
    index = peer_index()
    catalog = capability_catalog()
    llm = LLMClient(agent="front_desk")
    raw = llm.complete(
        system=("Route a customer support message to the departments that should handle it. "
                "Departments and their capability tags: " + json.dumps(catalog)
                + ' Respond as JSON {"departments": [names]} using only those department keys.'),
        messages=[{"role": "user", "text": state["text"]}],
        tier="fast",
    )
    try:
        depts = json.loads(raw).get("departments", [])
    except Exception:
        depts = []
    # keep only departments we actually discovered; fall back to a knowledge-style peer
    depts = [d for d in depts if d in index]
    if not depts:
        depts = ["knowledge"] if "knowledge" in index else list(index)[:1]
    return {"departments": depts}


async def delegate(state: FState) -> FState:
    """Fan out to all needed departments in PARALLEL, then collect results."""
    tasks = [_delegate(d, state["text"], state["context_id"]) for d in state["departments"]]
    results = await asyncio.gather(*tasks)
    return {"results": list(results)}


def _synthesize(results: list[DelegationResult]) -> str:
    """Merge completed specialist findings into one empathetic reply.

    INTERVIEW NOTE: this is the one place we spend Sonnet — merging independent
    department answers into a single coherent reply is the actual reasoning step.
    """
    llm = LLMClient(agent="front_desk")
    bundle = "\n".join(f"- {r.agent}: {r.text}" for r in results if r.text)
    return llm.complete(
        system="Synthesize a single empathetic support reply (final reply) from these "
               "department findings. Be concise and concrete.",
        messages=[{"role": "user", "text": bundle}],
        tier="reasoning",
    )


def collate(state: FState) -> FState:
    """Merge specialist outputs into one customer-facing reply.

    If a peer needs input, surface its question AND whatever the other peers have
    already resolved, and remember those completed results so they can be merged
    into the final reply once the customer answers (the flagship: Order's ETA must
    survive Billing's verification pause)."""
    results = state["results"]
    waiting = next((r for r in results if r.state == "input_required"), None)
    if waiting is not None:
        done = [r for r in results if r.state == "completed" and r.text]
        # WHY: don't throw away a peer that already answered just because another
        # peer paused. Show both now; merge fully on resume.
        parts = [r.text for r in done] + [waiting.text]
        return {"reply": "\n\n".join(parts), "waiting_on": waiting.agent,
                "prior_results": [r.model_dump() for r in done]}

    return {"reply": _synthesize(results), "waiting_on": None, "prior_results": []}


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

    # Resume: a peer was waiting for input — route this turn straight back to it,
    # then merge its result with whatever the other peers resolved last turn.
    if mem.get("waiting_on"):
        dept = mem["waiting_on"]
        result = await _delegate(dept, text, context_id)
        if result.state == "input_required":
            mem["waiting_on"] = dept   # still waiting (e.g. the digits didn't match)
            return {"reply": result.text, "waiting_on": dept,
                    "results": [result.model_dump()]}
        prior = [DelegationResult(**d) for d in mem.get("prior_results", [])]
        merged = prior + [result]
        mem["waiting_on"] = None
        mem["prior_results"] = []
        return {
            "reply": _synthesize(merged),
            "results": [r.model_dump() for r in merged],
            "waiting_on": None,
        }

    out = await _GRAPH.ainvoke({"text": text, "context_id": context_id})
    mem["waiting_on"] = out.get("waiting_on")
    mem["prior_results"] = out.get("prior_results", [])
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
