"""MCP client adapter — the agent side of the vertical axis.

Two real transports, one persistent session per server:
  * stdio -> spawn the department's FastMCP server as a subprocess (local/dev).
  * http  -> connect to a FastMCP server running as its OWN container over
             Streamable HTTP. This is the production shape: the tool server holds
             the only mount of the department database, so the agent process
             physically cannot reach the data except through the tool contract.
(mcp_mode=inproc bypasses this module: shared/tool_agent.py calls the FastMCP
registry in-process for $0, zero-overhead CI.)

INTERVIEW NOTE: the session is persistent. v1 spawned the server, handshook
(initialize -> list_tools) and tore it down on EVERY tool call — fine for one call,
but a ReAct loop makes several per turn and each spawn cost hundreds of ms. Now the
handshake happens once per process; a dead session is reconnected on the next call.
The sync graph nodes drive the async client through a dedicated event-loop thread.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
from contextlib import AsyncExitStack
from typing import Any

import structlog

logger = structlog.get_logger("mcp")

# WHY these bounds: a tool server that vanished mid-session leaves the MCP
# request waiting for a reply that never comes. The per-request read timeout
# turns that into an error the session can recover from (reconnect once), and
# the outer wait keeps everything inside Front Desk's delegation budget.
_CALL_TIMEOUT = 15.0
_TOOL_READ_TIMEOUT = 8.0
# WHY a short connect timeout: a dead tool server must surface as a quick, clean
# tool error (so the agent reports "carrier unavailable" itself) rather than eat
# the whole delegation budget and be cancelled by Front Desk.
_CONNECT_TIMEOUT = 3.0


def _server_params(server_module: str):
    from mcp import StdioServerParameters

    # the subprocess must import shared/ + agents/ and see the same DB/env
    env = dict(os.environ)
    env.setdefault("PYTHONPATH", ".")
    return StdioServerParameters(command=sys.executable, args=["-m", server_module], env=env)


def _unwrap(result) -> Any:
    """Turn a CallToolResult into the plain Python value the tool returned.

    FastMCP puts the value in structuredContent: a dict tool returns its dict; a
    list tool is wrapped as {"result": [...]} (top-level JSON must be an object)."""
    sc = result.structuredContent
    if sc is not None:
        if isinstance(sc, dict) and set(sc.keys()) == {"result"}:
            return sc["result"]
        return sc
    texts = [getattr(c, "text", "") for c in result.content]
    try:
        return json.loads(texts[0]) if texts else None
    except Exception:
        return texts


class _Session:
    """One long-lived MCP ClientSession, owned by a background event loop.

    WHY a dedicated loop thread: anyio's transport context managers are bound to
    the task that entered them, so the connection lives in one long-running task
    (`_keeper`) while individual tool calls are scheduled as separate tasks on the
    same loop. Callers are sync graph nodes; they block on a future."""

    def __init__(self, target: str, transport: str) -> None:
        self.target = target
        self.transport = transport
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._session = None
        self._close_evt: asyncio.Event | None = None
        self._ready: threading.Event = threading.Event()
        self._error: BaseException | None = None
        self._lock = threading.Lock()

    # -- lifecycle -------------------------------------------------------------
    def _start_loop(self) -> None:
        loop = asyncio.new_event_loop()
        self._loop = loop
        t = threading.Thread(target=loop.run_forever, name=f"mcp-{self.target}", daemon=True)
        t.start()
        self._thread = t

    async def _keeper(self) -> None:
        from mcp import ClientSession

        self._close_evt = asyncio.Event()
        try:
            async with AsyncExitStack() as stack:
                if self.transport == "http":
                    from mcp.client.streamable_http import streamable_http_client
                    read, write, _sid = await stack.enter_async_context(
                        streamable_http_client(self.target))
                else:
                    from mcp.client.stdio import stdio_client
                    read, write = await stack.enter_async_context(
                        stdio_client(_server_params(self.target)))
                session = await stack.enter_async_context(ClientSession(read, write))
                init = await session.initialize()
                logger.info("mcp_session_open", server=self.target, transport=self.transport,
                            server_name=getattr(init.serverInfo, "name", ""))
                self._session = session
                self._ready.set()
                await self._close_evt.wait()
        except BaseException as exc:  # noqa: BLE001 - surfaced to the caller
            self._error = exc
            self._ready.set()
        finally:
            self._session = None

    def _ensure(self) -> None:
        with self._lock:
            if self._session is not None:
                return
            if self._loop is None or not (self._thread and self._thread.is_alive()):
                self._start_loop()
            self._ready.clear()
            self._error = None
            keeper = asyncio.run_coroutine_threadsafe(self._keeper(), self._loop)
            self._ready.wait(timeout=_CONNECT_TIMEOUT)
            if self._error is not None:
                err, self._error = self._error, None
                raise RuntimeError(f"MCP connect to {self.target} failed: {err}") from err
            if self._session is None:
                keeper.cancel()   # don't leave a connect attempt dangling on the loop
                raise RuntimeError(f"MCP connect to {self.target} timed out after {_CONNECT_TIMEOUT}s")

    def close(self) -> None:
        with self._lock:
            if self._loop is None:
                return
            if self._close_evt is not None and self._session is not None:
                self._loop.call_soon_threadsafe(self._close_evt.set)
            self._session = None

    # -- calls ------------------------------------------------------------------
    def run(self, fn, retry_once: bool = True) -> Any:
        """Run `await fn(session)` on the session's loop; reconnect once on a
        transport failure (a crashed subprocess / dropped HTTP session)."""
        self._ensure()
        fut = asyncio.run_coroutine_threadsafe(fn(self._session), self._loop)
        try:
            return fut.result(timeout=_CALL_TIMEOUT)
        except Exception as exc:  # noqa: BLE001
            if isinstance(exc, _ToolError) or not retry_once:
                raise
            logger.warning("mcp_session_reset", server=self.target, error=str(exc))
            self.close()
            return self.run(fn, retry_once=False)


    async def arun(self, fn, retry_once: bool = True) -> Any:
        """Awaitable twin of run(): the caller's loop awaits the session loop's
        future instead of blocking a thread — what lets the async ReAct loop run
        several tool calls concurrently."""
        import asyncio
        await asyncio.to_thread(self._ensure)
        fut = asyncio.run_coroutine_threadsafe(fn(self._session), self._loop)
        try:
            return await asyncio.wait_for(asyncio.wrap_future(fut), timeout=_CALL_TIMEOUT)
        except Exception as exc:  # noqa: BLE001
            if isinstance(exc, _ToolError) or not retry_once:
                raise
            logger.warning("mcp_session_reset", server=self.target, error=str(exc))
            self.close()
            return await self.arun(fn, retry_once=False)


class _ToolError(RuntimeError):
    """The tool ran and reported an error (isError) — not a transport failure,
    so it must NOT trigger a reconnect-and-retry (the tool may not be idempotent)."""


_SESSIONS: dict[tuple[str, str], _Session] = {}
_SESSIONS_LOCK = threading.Lock()


def session_for(target: str, transport: str = "stdio") -> _Session:
    key = (transport, target)
    with _SESSIONS_LOCK:
        s = _SESSIONS.get(key)
        if s is None:
            s = _SESSIONS[key] = _Session(target, transport)
        return s


def close_all() -> None:
    with _SESSIONS_LOCK:
        for s in _SESSIONS.values():
            s.close()
        _SESSIONS.clear()


def _spanned(name: str, attrs: dict, fn):
    from shared.telemetry import span
    with span(name, **attrs):
        return fn()


def _tools_from(res) -> list[dict]:
    return [{
        "name": t.name,
        "description": t.description or "",
        "input_schema": t.inputSchema,
        "annotations": t.annotations.model_dump(exclude_none=True) if t.annotations else None,
    } for t in res.tools]


def _call_fn(tool: str, arguments: dict):
    async def fn(session):
        from datetime import timedelta
        res = await session.call_tool(tool, arguments,
                                      read_timeout_seconds=timedelta(seconds=_TOOL_READ_TIMEOUT))
        if res.isError:
            msg = [getattr(c, "text", "") for c in res.content]
            raise _ToolError(f"MCP tool {tool!r} returned an error: {msg}")
        return _unwrap(res)
    return fn


async def alist_tools(target: str, transport: str = "stdio") -> list[dict]:
    from shared.telemetry import span
    with span("mcp.list_tools", **{"mcp.server": target, "mcp.transport": transport}):
        async def fn(session):
            return _tools_from(await session.list_tools())
        return await session_for(target, transport).arun(fn)


async def acall_tool(target: str, tool: str, arguments: dict, transport: str = "stdio") -> Any:
    from shared.telemetry import span
    with span("mcp.call_tool", **{"mcp.tool": tool, "mcp.server": target,
                                  "mcp.transport": transport}):
        return await session_for(target, transport).arun(_call_fn(tool, arguments))


def list_tools(target: str, transport: str = "stdio") -> list[dict]:
    """The MCP discovery handshake: what tools does this server expose?

    Returns [{"name", "description", "input_schema", "annotations"}] — the JSON
    schemas the model will reason over, plus the behavioural hints (readOnly /
    idempotent / destructive) the agent uses to pick a retry policy."""
    async def fn(session):
        res = await session.list_tools()
        return [{
            "name": t.name,
            "description": t.description or "",
            "input_schema": t.inputSchema,
            "annotations": t.annotations.model_dump(exclude_none=True) if t.annotations else None,
        } for t in res.tools]

    return _spanned("mcp.list_tools", {"mcp.server": target, "mcp.transport": transport},
                    lambda: session_for(target, transport).run(fn))


def call_tool(target: str, tool: str, arguments: dict, transport: str = "stdio") -> Any:
    """Call one MCP tool synchronously (safe from sync graph nodes)."""
    return _spanned("mcp.call_tool", {"mcp.tool": tool, "mcp.server": target,
                                      "mcp.transport": transport},
                    lambda: session_for(target, transport).run(_call_fn(tool, arguments)))
