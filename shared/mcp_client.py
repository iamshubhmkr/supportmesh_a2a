"""MCP client adapter (mcp_mode=stdio).

Spawns a department's FastMCP server as a subprocess and calls its tools over the
REAL MCP protocol (initialize -> list_tools -> call_tool). Kept here so each agent's
tool access is a thin switch:
  * inproc -> direct in-process function call (CI/dev, zero overhead)
  * stdio  -> the genuine protocol handshake against the server subprocess

INTERVIEW NOTE: this is the vertical axis (agent -> its own tools) actually spoken
over MCP, not faked with a Python import. Per call we spawn the server, handshake,
and tear down — simple and obviously-correct; a persistent session is a production
optimization (and lands naturally in the LangGraph/ReAct rebuild).
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
from typing import Any


def _server_params(server_module: str):
    from mcp import StdioServerParameters

    # the subprocess must import shared/ + agents/ and see the same DB/env
    env = dict(os.environ)
    env.setdefault("PYTHONPATH", ".")
    return StdioServerParameters(
        command=sys.executable, args=["-m", server_module], env=env)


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


async def _with_session(server_module: str, fn):
    from mcp import ClientSession
    from mcp.client.stdio import stdio_client

    async with stdio_client(_server_params(server_module)) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            return await fn(session)


def _run(coro) -> Any:
    """Run a coroutine to completion even when an event loop is already running on
    this thread (agent handlers run inside one) — use a dedicated worker thread."""
    box: dict[str, Any] = {}

    def runner() -> None:
        try:
            box["value"] = asyncio.run(coro)
        except BaseException as exc:  # noqa: BLE001 - re-raised on the caller's thread
            box["error"] = exc

    t = threading.Thread(target=runner)
    t.start()
    t.join()
    if "error" in box:
        raise box["error"]
    return box["value"]


def list_tools(server_module: str) -> list[str]:
    """The MCP discovery handshake: what tools does this server expose?"""
    async def fn(session):
        tools = await session.list_tools()
        return [t.name for t in tools.tools]

    return _run(_with_session(server_module, fn))


def call_tool(server_module: str, tool: str, arguments: dict) -> Any:
    """Call one MCP tool over stdio, synchronously (safe from sync graph nodes)."""
    async def fn(session):
        res = await session.call_tool(tool, arguments)
        if res.isError:
            msg = [getattr(c, "text", "") for c in res.content]
            raise RuntimeError(f"MCP tool {tool!r} returned an error: {msg}")
        return _unwrap(res)

    return _run(_with_session(server_module, fn))
