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
from shared.resilience import CircuitBreaker
from agents.front_desk.discovery import peer_index, capability_catalog

class _ConversationMemory:
    """Front Desk's per-context memory: which peer is waiting_on input and the
    prior_results carried across that pause.

    Redis-backed when TASK_STORE_BACKEND=redis (the same knob as the A2A task
    store — one switch for "state survives a restart"), so restarting Front Desk
    mid-negotiation doesn't orphan the customer's pause; a plain dict otherwise
    so tests and local dev stay infra-free."""

    def __init__(self) -> None:
        self._local: dict[str, dict] = {}
        self._redis = None
        self._tried = False

    def _client(self):
        if not self._tried:
            self._tried = True
            s = get_settings()
            if s.task_store_backend == "redis":
                from shared.redis_util import redis_or_none
                self._redis = redis_or_none(s.redis_url, feature="front_desk_memory")
        return self._redis

    def get(self, context_id: str) -> dict:
        r = self._client()
        if r is not None:
            raw = r.get(f"fd:mem:{context_id}")
            return json.loads(raw) if raw else {}
        return dict(self._local.get(context_id, {}))

    def set(self, context_id: str, mem: dict) -> None:
        r = self._client()
        if r is not None:
            r.set(f"fd:mem:{context_id}", json.dumps(mem),
                  ex=get_settings().conversation_ttl_seconds)
        else:
            self._local[context_id] = mem

    def clear(self, context_id: str | None = None) -> None:
        r = self._client()
        if context_id is None:
            self._local.clear()
            if r is not None:
                for key in r.scan_iter("fd:mem:*"):
                    r.delete(key)
        else:
            self._local.pop(context_id, None)
            if r is not None:
                r.delete(f"fd:mem:{context_id}")


# Front Desk's own conversation memory (per customer context).
_MEM = _ConversationMemory()

# Stops Front Desk from hammering a peer that's down (opens after N failures).
_BREAKER = CircuitBreaker(
    fail_threshold=get_settings().circuit_fail_threshold,
    reset_seconds=get_settings().circuit_reset_seconds,
)

# Live task-board feed: per-context sinks that receive delegation lifecycle events
# as they happen (the SSE endpoint registers a queue here). In http mode these are
# the REAL A2A stream events from the peer; inproc emits delegated -> terminal.
_EVENT_SINKS: dict[str, object] = {}


def subscribe_events(context_id: str, sink) -> None:
    _EVENT_SINKS[context_id] = sink


def unsubscribe_events(context_id: str) -> None:
    _EVENT_SINKS.pop(context_id, None)


def _emit_event(context_id: str, event: dict) -> None:
    sink = _EVENT_SINKS.get(context_id)
    if sink is None:
        return
    try:
        sink(event)  # sinks must be non-blocking (e.g. asyncio.Queue.put_nowait)
    except Exception:  # noqa: BLE001 - a broken listener must never fail a turn
        pass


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
    # circuit breaker: if this peer has been failing, skip it and degrade now rather
    # than wait out another timeout on a service that's clearly down.
    if _BREAKER.is_open(dept):
        _emit_event(context_id, {"agent": dept, "state": "failed"})
        return DelegationResult(agent=dept, state="failed",
            text=f"The {dept} service is temporarily unavailable, so I'm proceeding without it.")
    _emit_event(context_id, {"agent": dept, "state": "delegated"})
    try:
        if s.a2a_mode == "http":
            # endpoint comes from config-driven discovery, not a hardcoded map, so a
            # new department is reachable just by adding it to EXTRA_PEERS.
            url = s.peer_endpoints().get(dept)
            if not url:
                raise RuntimeError(f"no endpoint configured for {dept}")
            res = await asyncio.wait_for(
                call_peer_http(url, text, context_id,
                               # forward the peer's REAL lifecycle stream to the board
                               on_event=lambda ev: _emit_event(context_id, {"agent": dept, **ev})),
                timeout=s.delegate_timeout_seconds)
            # call_peer_http labels the result with the peer URL; normalize to the
            # department name so collate()/resume can key on it.
            res.agent = dept
        else:
            handler = get_peer(dept)
            if handler is None:
                raise RuntimeError(f"{dept} is not registered")
            res = await asyncio.wait_for(
                handler(text, context_id), timeout=s.delegate_timeout_seconds)
            # inproc peers don't stream; report the terminal state ourselves
            _emit_event(context_id, {"agent": dept, "state": res.state})
        # the peer answered (even a clean failed/rejected means it's up) -> close circuit
        _BREAKER.record_success(dept)
        return res
    except Exception as e:
        # transport error / timeout / peer down -> count against the breaker + degrade
        _BREAKER.record_failure(dept)
        _emit_event(context_id, {"agent": dept, "state": "failed"})
        return DelegationResult(agent=dept, state="failed",
            text=f"The {dept} service didn't respond ({type(e).__name__}); I'll proceed without it.")


def classify(state: FState) -> FState:
    """Route the message to departments by matching it against discovered card tags.

    The capability catalog is built from whatever cards are reachable — Front Desk
    has no built-in knowledge of which department does what. Add a peer's card and
    it becomes routable here with no code change. (Demo this in interviews.)
    """
    index = peer_index()
    catalog = capability_catalog()
    llm = LLMClient(agent="front_desk", session=state.get("context_id"))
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


def _synthesize(results: list[DelegationResult], context_id: str | None = None) -> str:
    """Merge completed specialist findings into one empathetic reply.

    INTERVIEW NOTE: this is the one place we spend Sonnet — merging independent
    department answers into a single coherent reply is the actual reasoning step.
    """
    llm = LLMClient(agent="front_desk", session=context_id)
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
        degraded = [r for r in results if r.state in ("failed", "rejected") and r.text]
        # WHY: don't throw away a peer that already answered (or surface that one is
        # unavailable) just because another peer paused. Show all now; only completed
        # results are carried forward to merge on resume.
        parts = [r.text for r in done] + [r.text for r in degraded] + [waiting.text]
        return {"reply": "\n\n".join(parts), "waiting_on": waiting.agent,
                "prior_results": [r.model_dump() for r in done]}

    return {"reply": _synthesize(results, state.get("context_id")),
            "waiting_on": None, "prior_results": []}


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
    """Entry point for the UI / customer-facing A2A server.

    Wraps the turn in a span and, on a resolved turn, attaches cost-per-resolution
    (the conversation's total LLM spend, read from the per-session counter)."""
    from shared.telemetry import span
    from shared.llm_client import session_cost

    with span("front_desk.handle", **{"supportmesh.context_id": context_id or ""}) as sp:
        result = await _handle_customer(text, context_id)
        if not result.get("waiting_on"):
            result["cost_usd"] = round(session_cost(context_id), 6)
            if sp is not None:
                try:
                    sp.set_attribute("supportmesh.cost_usd", result["cost_usd"])
                except Exception:
                    pass
        return result


async def _handle_customer(text: str, context_id: str) -> dict:
    mem = _MEM.get(context_id)

    # Resume: a peer was waiting for input — route this turn straight back to it,
    # then merge its result with whatever the other peers resolved last turn.
    if mem.get("waiting_on"):
        dept = mem["waiting_on"]
        result = await _delegate(dept, text, context_id)
        if result.state == "input_required":
            # still waiting (e.g. the digits didn't match) — keep the pause as-is
            return {"reply": result.text, "waiting_on": dept,
                    "results": [result.model_dump()]}
        prior = [DelegationResult(**d) for d in mem.get("prior_results", [])]
        merged = prior + [result]
        _MEM.set(context_id, {"waiting_on": None, "prior_results": []})
        # WHY: this path runs directly on the event loop (not inside a graph node
        # the way collate() does), so the blocking Sonnet call goes off-loop.
        reply = await asyncio.to_thread(_synthesize, merged, context_id)
        return {
            "reply": reply,
            "results": [r.model_dump() for r in merged],
            "waiting_on": None,
        }

    out = await _GRAPH.ainvoke({"text": text, "context_id": context_id})
    _MEM.set(context_id, {"waiting_on": out.get("waiting_on"),
                          "prior_results": out.get("prior_results", [])})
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
