"""A ReAct tool-calling agent as an ASYNC, checkpointable LangGraph over MCP tools.

The loop:  agent (LLM turn with the discovered tool schemas) -> tools (execute
the calls it made — unguarded ones concurrently — feed results back) -> agent
... until the model calls the terminal `report_outcome` tool (or just answers),
or max_steps is hit.

INTERVIEW NOTE: the model — not the code — decides which tool to call and with
what arguments, from schemas it DISCOVERED over MCP (`list_tools`). The agent
starts with zero built-in knowledge of its tools. Three things are deliberately
not left to the model:
  * guards: a pre-execution hook per tool. Billing wraps `issue_refund` in
    LangGraph `interrupt()`s — card verification by the CUSTOMER and, above a
    threshold, approval by a Finance OPERATOR. Both are human-in-the-loop pauses
    on the dangerous action; on the wire they are A2A INPUT_REQUIRED.
  * retry policy: read from the MCP tool annotations — a read (readOnlyHint) or
    a key-guarded write (idempotentHint) is retried with jitter; a destructive
    tool without an idempotency guarantee is never retried.
  * the outcome contract: `report_outcome` is a local (non-MCP) tool that forces
    a structured stop: status + summary, which maps onto the A2A task state.
Async: nodes are coroutines; the tools node runs unguarded tool calls with
asyncio.gather (guarded ones run sequentially in the node's own task, because
interrupt() resume values are matched by order). Progress ("calling
find_charges…") is reported through a contextvar sink that the A2A executor
turns into WORKING status updates, so the task board sees the agent think.
Why hand-rolled instead of langchain's create_react_agent: every model turn must
go through shared/llm_client.py (budget breaker, cache, cost counters); a
ChatBedrockConverse would bypass all three.
"""
from __future__ import annotations

import asyncio
import contextvars
import json
from dataclasses import dataclass, field
from typing import Any, Callable, TypedDict

import structlog
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command

from shared.config import get_settings
from shared.llm_client import LLMClient, ToolSpec, tool_result_message
from shared.schemas import DelegationResult

logger = structlog.get_logger("tool_agent")

REPORT_TOOL = "report_outcome"
_REPORT_SPEC = ToolSpec(
    name=REPORT_TOOL,
    description="Finish: report the outcome to the customer-facing agent. Call this "
                "exactly once, when you have enough evidence to conclude.",
    input_schema={
        "type": "object",
        "properties": {
            "status": {"type": "string", "enum": ["completed", "rejected", "failed"],
                       "description": "completed = handled; rejected = cannot act on this "
                                      "request; failed = a system we depend on is down."},
            "summary": {"type": "string",
                        "description": "One or two customer-facing sentences."},
        },
        "required": ["status", "summary"],
    },
)

# ---- progress sink (set by the A2A executor / Front Desk; read by the loop) -----
_PROGRESS: contextvars.ContextVar[Callable[[str], None] | None] = contextvars.ContextVar(
    "supportmesh_progress", default=None)


def set_progress_sink(sink: Callable[[str], None] | None):
    return _PROGRESS.set(sink)


def reset_progress_sink(token) -> None:
    try:
        _PROGRESS.reset(token)
    except (ValueError, LookupError):   # token from another context: just clear
        _PROGRESS.set(None)


def report_progress(text: str) -> None:
    sink = _PROGRESS.get()
    if sink is not None:
        try:
            sink(text)
        except Exception:  # noqa: BLE001 - progress is best-effort
            pass


class ToolBackend:
    """Where the tools live, per mcp_mode:
      inproc -> the FastMCP registry in this process (same schemas, no transport).
      stdio  -> the server as a subprocess, spoken over MCP.
      http   -> the server as its own service, spoken over Streamable HTTP."""

    def __init__(self, fastmcp, server_module: str, url_setting: str) -> None:
        self._fastmcp = fastmcp
        self._module = server_module
        self._url_setting = url_setting  # read lazily: settings can change in tests

    @property
    def _url(self) -> str:
        return getattr(get_settings(), self._url_setting)

    @property
    def mode(self) -> str:
        return get_settings().mcp_mode

    def _target(self) -> str:
        return self._url if self.mode == "http" else self._module

    async def alist_tools(self) -> list[dict]:
        if self.mode in ("stdio", "http"):
            from shared import mcp_client
            return await mcp_client.alist_tools(self._target(), transport=self.mode)
        tools = await self._fastmcp.list_tools()
        return [{"name": t.name, "description": t.description or "",
                 "input_schema": t.inputSchema,
                 "annotations": t.annotations.model_dump(exclude_none=True)
                 if t.annotations else None} for t in tools]

    async def acall(self, name: str, arguments: dict) -> Any:
        if self.mode in ("stdio", "http"):
            from shared import mcp_client
            return await mcp_client.acall_tool(self._target(), name, arguments,
                                               transport=self.mode)
        from shared.telemetry import span
        with span("mcp.call_tool", **{"mcp.tool": name, "mcp.server": self._module,
                                      "mcp.transport": "inproc"}):
            # the registry validates arguments against the tool's schema, exactly as
            # the server would over the wire; only the transport is skipped.
            return await self._fastmcp._tool_manager.call_tool(name, arguments)

    # sync conveniences for tests / scripts
    def list_tools(self) -> list[dict]:
        return _run_sync(self.alist_tools())

    def call(self, name: str, arguments: dict) -> Any:
        return _run_sync(self.acall(name, arguments))


def _run_sync(coro):
    """Run a coroutine from sync code whether or not this thread has a running loop."""
    import threading
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    box: dict = {}

    def runner():
        try:
            box["v"] = asyncio.run(coro)
        except BaseException as exc:  # noqa: BLE001 - re-raised on the caller thread
            box["e"] = exc

    t = threading.Thread(target=runner)
    t.start()
    t.join()
    if "e" in box:
        raise box["e"]
    return box["v"]


# guard(arguments, tool_log) -> None to proceed, or a dict to return as the tool's
# (error) result without executing it. May call langgraph's interrupt().
Guard = Callable[[dict, list[dict]], dict | None]


@dataclass
class ToolAgentSpec:
    agent: str
    system: str
    backend: Any
    guards: dict[str, Guard] = field(default_factory=dict)
    # tool name -> artifact key (results of these tools become the A2A artifact)
    artifact_keys: dict[str, str] = field(default_factory=dict)
    max_steps: int = 8
    tier: str = "fast"


class TState(TypedDict, total=False):
    text: str
    context_id: str
    messages: list[dict]
    tool_log: list[dict]      # [{"name", "arguments", "result", "is_error"}]
    steps: int
    outcome: dict | None      # {"status", "summary"}
    # False when an OPERATOR resumed the graph: the customer hasn't seen the
    # outcome yet, so the next customer turn delivers it instead of starting over.
    delivered: bool


_DISCOVERY: dict[tuple[str, str], tuple[list[ToolSpec], dict[str, dict]]] = {}


async def _discover(spec: ToolAgentSpec) -> tuple[list[ToolSpec], dict[str, dict]]:
    """Tool schemas for the model + annotations for the retry policy. Cached per
    process: discovery is one MCP round trip, and the tool set is static."""
    key = (spec.agent, spec.backend.mode)
    cache = _DISCOVERY.get(key)
    if cache is None:
        raw = await spec.backend.alist_tools()
        specs = [ToolSpec(name=t["name"], description=t["description"],
                          input_schema=t["input_schema"]) for t in raw]
        ann = {t["name"]: (t.get("annotations") or {}) for t in raw}
        logger.info("mcp_tools_discovered", agent=spec.agent, mode=spec.backend.mode,
                    tools=[t["name"] for t in raw])
        cache = _DISCOVERY[key] = (specs, ann)
    return cache


def reset_discovery() -> None:
    _DISCOVERY.clear()


def _is_safe_to_retry(annotations: dict) -> bool:
    # WHY: retries are only safe for reads or explicitly idempotent writes. The
    # server declares that via MCP annotations, so the policy is data, not code.
    return bool(annotations.get("readOnlyHint") or annotations.get("idempotentHint"))


def build_tool_agent(spec: ToolAgentSpec, checkpointer=None):
    async def agent_node(state: TState) -> TState:
        tools, _ = await _discover(spec)
        llm = LLMClient(agent=spec.agent, session=state.get("context_id"))
        messages = state.get("messages") or [{"role": "user", "text": state["text"]}]
        report_progress("thinking")
        resp = await llm.acomplete_with_tools(spec.system, messages,
                                              tools=tools + [_REPORT_SPEC], tier=spec.tier)
        new_messages = messages + [resp.as_message()]
        if not resp.tool_calls:
            # a model that answers in prose instead of calling report_outcome
            return {"messages": new_messages, "steps": state.get("steps", 0) + 1,
                    "outcome": {"status": "completed", "summary": resp.text or ""}}
        return {"messages": new_messages, "steps": state.get("steps", 0) + 1}

    async def tools_node(state: TState) -> TState:
        _, annotations = await _discover(spec)
        messages = list(state["messages"])
        calls = messages[-1].get("tool_calls") or []
        tool_log = list(state.get("tool_log") or [])
        outcome = None
        results: dict[str, dict] = {}

        # 1) unguarded tools run CONCURRENTLY (independent reads, typically)
        plain = [c for c in calls if c["name"] != REPORT_TOOL and c["name"] not in spec.guards]
        if plain:
            report_progress("calling " + ", ".join(c["name"] for c in plain))
            outs = await asyncio.gather(*[
                _execute(spec, annotations, c["name"], c.get("arguments") or {}, tool_log)
                for c in plain])
            for c, (result, is_error) in zip(plain, outs, strict=True):
                tool_log.append({"name": c["name"], "arguments": c.get("arguments") or {},
                                 "result": result, "is_error": is_error})
                results[c["id"]] = {"id": c["id"], "content": result, "is_error": is_error}

        # 2) guarded tools run one at a time in THIS task: a guard may interrupt(),
        #    and LangGraph matches resume values to interrupts by order.
        for c in calls:
            name, args = c["name"], dict(c.get("arguments") or {})
            if name == REPORT_TOOL:
                outcome = {"status": args.get("status", "completed"),
                           "summary": args.get("summary", "")}
                results[c["id"]] = {"id": c["id"], "content": {"ok": True}}
            elif name in spec.guards:
                report_progress(f"calling {name}")
                result, is_error = await _execute(spec, annotations, name, args, tool_log)
                tool_log.append({"name": name, "arguments": args, "result": result,
                                 "is_error": is_error})
                results[c["id"]] = {"id": c["id"], "content": result, "is_error": is_error}

        messages.append(tool_result_message([results[c["id"]] for c in calls if c["id"] in results]))
        return {"messages": messages, "tool_log": tool_log, "outcome": outcome}

    def after_agent(state: TState) -> str:
        return END if state.get("outcome") else "tools"

    def after_tools(state: TState) -> str:
        if state.get("outcome"):
            return END
        if state.get("steps", 0) >= spec.max_steps:
            return "give_up"
        return "agent"

    def give_up(state: TState) -> TState:
        return {"outcome": {"status": "failed",
                            "summary": "I couldn't reach a conclusion on this request; "
                                       "a specialist will follow up."}}

    g = StateGraph(TState)
    g.add_node("agent", agent_node)
    g.add_node("tools", tools_node)
    g.add_node("give_up", give_up)
    g.add_edge(START, "agent")
    g.add_conditional_edges("agent", after_agent, {"tools": "tools", END: END})
    g.add_conditional_edges("tools", after_tools, {"agent": "agent", "give_up": "give_up", END: END})
    g.add_edge("give_up", END)
    return g.compile(checkpointer=checkpointer)


async def _execute(spec: ToolAgentSpec, annotations: dict[str, dict], name: str, args: dict,
                   tool_log: list[dict]) -> tuple[Any, bool]:
    guard = spec.guards.get(name)
    if guard is not None:
        blocked = guard(args, tool_log)  # sync; may raise GraphInterrupt (a pause)
        if blocked is not None:
            return blocked, True
    from shared.metrics import inc
    try:
        if _is_safe_to_retry(annotations.get(name, {})):
            from shared.resilience import aretry
            result = await aretry(lambda: spec.backend.acall(name, args),
                                  attempts=get_settings().tool_retry_attempts)
        else:
            result = await spec.backend.acall(name, args)
        inc("supportmesh_tool_calls_total", agent=spec.agent, tool=name, outcome="ok")
        return result, False
    except Exception as exc:  # noqa: BLE001 - the model gets the error as data
        logger.warning("tool_error", agent=spec.agent, tool=name, error=str(exc))
        inc("supportmesh_tool_calls_total", agent=spec.agent, tool=name, outcome="error")
        return {"error": f"{name} failed: {exc}"}, True


def artifact_from_log(spec: ToolAgentSpec, tool_log: list[dict]) -> dict | None:
    art: dict = {}
    for entry in tool_log:
        if entry["is_error"]:
            continue
        key = spec.artifact_keys.get(entry["name"])
        if key:
            art[key] = entry["result"]
    return art or None


def _result_from(spec: ToolAgentSpec, values: dict) -> DelegationResult:
    outcome = values.get("outcome") or {"status": "failed", "summary": "No outcome reported."}
    return DelegationResult(agent=spec.agent, state=outcome["status"], text=outcome["summary"],
                            artifact=artifact_from_log(spec, values.get("tool_log") or []))


def _pending_interrupt(snapshot) -> dict | None:
    """The value of the interrupt the graph is paused on, if any."""
    if snapshot is None:
        return None
    # WHY interrupts, not `next`: a graph paused inside a node reports the pending
    # Interrupt on the snapshot (and its task); `next` may be empty for a second
    # interrupt raised in the same node after the first was resumed.
    for i in getattr(snapshot, "interrupts", ()) or ():
        return i.value if isinstance(i.value, dict) else {"question": str(i.value)}
    for t in getattr(snapshot, "tasks", ()) or ():
        for i in getattr(t, "interrupts", ()) or ():
            return i.value if isinstance(i.value, dict) else {"question": str(i.value)}
    return None


AWAITING_OPERATOR_TEXT = ("This refund is awaiting approval from our Finance team. I'll "
                          "confirm as soon as it's approved — no action needed from you.")


async def arun_turn(graph, spec: ToolAgentSpec, text: str, context_id: str,
                    actor: str = "customer", payload: Any = None) -> DelegationResult:
    """Drive one turn. actor="customer": start a trajectory, resume a customer
    pause with `text`, deliver an operator-resumed outcome, or hold while an
    operator pause is pending. actor="operator": resume an operator pause with
    `payload` (e.g. {"approved": true, "by": "finance-lead"})."""
    cfg = {"configurable": {"thread_id": context_id or "default"}}
    snap = await graph.aget_state(cfg) if graph.checkpointer is not None else None
    pending = _pending_interrupt(snap)

    if actor == "operator":
        if not pending or pending.get("audience") != "operator":
            raise LookupError(f"no operator approval pending for {context_id!r}")
        # the outcome this produces is for the customer, who hasn't seen it yet
        out = await graph.ainvoke(Command(resume=payload, update={"delivered": False}), cfg)
        return _result_from(spec, out)

    if snap is not None and pending is None and snap.values.get("outcome") \
            and snap.values.get("delivered") is False:
        # an operator finished the trajectory since the customer last spoke
        await graph.aupdate_state(cfg, {"delivered": True})
        return _result_from(spec, snap.values)

    if pending and pending.get("audience") == "operator":
        # the customer talked while Finance still hasn't answered: don't consume
        # their message as the operator's decision — hold the pause.
        return DelegationResult(agent=spec.agent, state="input_required",
                                text=AWAITING_OPERATOR_TEXT)

    if pending:
        out = await graph.ainvoke(Command(resume=text), cfg)
    else:
        out = await graph.ainvoke({"text": text, "context_id": context_id, "messages": [],
                                   "tool_log": [], "steps": 0, "outcome": None,
                                   "delivered": True}, cfg)

    interrupts = out.get("__interrupt__")
    if interrupts:
        value = interrupts[0].value
        if isinstance(value, dict) and value.get("audience") == "operator":
            _note_awaiting(spec, context_id, value)
            return DelegationResult(agent=spec.agent, state="input_required",
                                    text=AWAITING_OPERATOR_TEXT)
        return DelegationResult(agent=spec.agent, state="input_required",
                                text=value["question"] if isinstance(value, dict) else str(value))
    return _result_from(spec, out)


def run_turn(graph, spec: ToolAgentSpec, text: str, context_id: str) -> DelegationResult:
    """Sync convenience (tests/scripts)."""
    return _run_sync(arun_turn(graph, spec, text, context_id))


# ---- operator approvals registry (what Finance sees in the console) -----------
_AWAITING: dict[str, dict[str, dict]] = {}   # agent -> context_id -> interrupt payload


def _note_awaiting(spec: ToolAgentSpec, context_id: str, value: dict) -> None:
    _AWAITING.setdefault(spec.agent, {})[context_id] = value
    logger.info("awaiting_operator", agent=spec.agent, context_id=context_id,
                question=value.get("question"))


def pending_approvals(spec: ToolAgentSpec, graph=None) -> dict[str, dict]:
    """Contexts paused on an operator interrupt.

    WHY scan the checkpointer too: the in-memory registry dies with the process,
    but the pause itself is durable (Redis checkpoints). After a Billing restart
    the console must still list it, so rebuild the view from checkpoint state."""
    found = dict(_AWAITING.get(spec.agent, {}))
    saver = getattr(graph, "checkpointer", None) if graph is not None else None
    storage = getattr(saver, "storage", None)
    if storage:
        for thread_id in list(storage.keys()):
            if thread_id in found:
                continue
            try:
                value = _pending_interrupt(graph.get_state({"configurable": {"thread_id": thread_id}}))
            except Exception:  # noqa: BLE001 - a corrupt thread must not hide the others
                continue
            if value and value.get("audience") == "operator":
                found[thread_id] = value
    return found


async def resolve_approval(graph, spec: ToolAgentSpec, context_id: str, approved: bool,
                           by: str = "operator", note: str = "") -> DelegationResult:
    res = await arun_turn(graph, spec, "", context_id, actor="operator",
                          payload={"approved": approved, "by": by, "note": note})
    _AWAITING.get(spec.agent, {}).pop(context_id, None)
    return res


async def ahandle(graph, spec: ToolAgentSpec, text: str, context_id: str) -> DelegationResult:
    """The async A2A handler shape.

    WHY two paths: in http mode this agent is its own process, so the async
    graph runs natively on the service's event loop (tool calls overlap, nothing
    blocks). In inproc mode Front Desk runs us INSIDE its own graph node, and a
    nested LangGraph inherits the parent's run context through contextvars — an
    interrupt() here would be attributed to Front Desk's graph. So inproc runs
    the graph on a fresh event loop in a worker thread (fresh context), carrying
    only the OTel context and the progress sink across."""
    if get_settings().a2a_mode == "http":
        return await arun_turn(graph, spec, text, context_id)

    from shared.telemetry import current_context, use_context
    ctx, sink = current_context(), _PROGRESS.get()
    loop = asyncio.get_running_loop()
    if sink is not None:
        # progress must be delivered on the caller's loop, not the worker's
        caller_sink, sink = sink, (lambda m: loop.call_soon_threadsafe(caller_sink, m))

    def _job():
        with use_context(ctx):
            token = _PROGRESS.set(sink)
            try:
                return asyncio.run(arun_turn(graph, spec, text, context_id))
            finally:
                _PROGRESS.reset(token)

    return await loop.run_in_executor(None, _job)


# ---- helpers for scripted mock policies -------------------------------------
def last_tool_result(messages: list[dict]) -> tuple[str, Any, bool] | None:
    """(tool name, result, is_error) of the most recent tool result, or None if
    the last message is plain user text. Used by the $0 mock policies."""
    if not messages or not messages[-1].get("tool_results"):
        return None
    tr = messages[-1]["tool_results"][-1]
    names = {}
    for m in messages:
        for tc in m.get("tool_calls") or []:
            names[tc["id"]] = tc["name"]
    return names.get(tr["id"], ""), tr.get("content"), bool(tr.get("is_error"))


def user_text(messages: list[dict]) -> str:
    for m in messages:
        if m.get("role") == "user" and m.get("text"):
            return m["text"]
    return ""


def dumps(x: Any) -> str:
    return json.dumps(x, default=str)
