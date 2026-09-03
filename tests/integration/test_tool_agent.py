"""The ReAct tool agents: the model decides the tool calls from schemas it
discovered over MCP; guards, annotation-driven retries and the outcome contract
sit around it. Plus the Streamable-HTTP transport: the MCP server as its own
service, reached over the network (mcp_mode=http)."""
from __future__ import annotations

import os
import socket
import threading
import time

import pytest


def _trajectory(graph, ctx: str) -> list[str]:
    """Tool names in the order the model called them (from the checkpoint)."""
    st = graph.get_state({"configurable": {"thread_id": ctx}})
    return [e["name"] for e in st.values.get("tool_log", [])]


@pytest.mark.asyncio
async def test_billing_trajectory_is_model_driven():
    """find_charges -> (pause) -> issue_refund: the tool order is the model's
    decision, recorded in the checkpointed trajectory."""
    import agents.billing.agent as billing
    from shared.tool_agent import _DISCOVERY

    ctx = "traj-1"
    t1 = await billing.handle("I was charged twice for order #4521", ctx)
    assert t1.state == "input_required"
    assert _trajectory(billing._GRAPH, ctx) == ["find_charges"]
    # discovery happened over the tool backend, not a hardcoded list
    specs, ann = _DISCOVERY[("billing", "inproc")]
    assert {s.name for s in specs} == {"find_charges", "issue_refund"}
    assert ann["find_charges"]["readOnlyHint"] is True

    t2 = await billing.handle("4242", ctx)
    assert t2.state == "completed"
    assert _trajectory(billing._GRAPH, ctx) == ["find_charges", "issue_refund"]
    # the guard pinned a deterministic idempotency key (one charge = one key)
    assert t2.artifact["refund"]["idempotency_key"] == "refund-chg_1002"


@pytest.mark.asyncio
async def test_refund_guard_blocks_unverified_charge():
    """Even if the model asks to refund a charge it never investigated, the guard
    refuses — the refund tool is never executed."""
    import agents.billing.agent as billing
    from agents.billing import mcp_server as tools

    blocked = billing._verify_before_refund({"charge_id": "chg_1100"}, tool_log=[])
    assert blocked and blocked["error"] == "refund_blocked"
    assert tools.find_charges_impl("4533")[0]["status"] == "captured"  # untouched


@pytest.mark.asyncio
async def test_retry_policy_comes_from_annotations(monkeypatch):
    """find_charges (readOnlyHint) is retried on a blip. issue_refund is retried
    too — but ONLY because the server advertises idempotentHint (it is keyed), and
    when it stays down the model gets the error and reports 'failed'."""
    import agents.billing.agent as billing
    from agents.billing import mcp_server as tools

    reads = {"n": 0}
    real_find = tools.find_charges_impl

    def flaky_find(order_id):
        reads["n"] += 1
        if reads["n"] == 1:
            raise RuntimeError("db blip")
        return real_find(order_id)

    refunds = {"n": 0}

    def broken_refund(charge_id, idempotency_key):
        refunds["n"] += 1
        raise RuntimeError("gateway down")

    monkeypatch.setattr(tools, "find_charges_impl", flaky_find)
    monkeypatch.setattr(tools, "issue_refund_impl", broken_refund)
    ctx = "retry-1"
    t1 = await billing.handle("charged twice on #4521", ctx)
    assert t1.state == "input_required" and reads["n"] == 2
    t2 = await billing.handle("4242", ctx)
    from shared.config import get_settings
    assert t2.state == "failed"
    assert refunds["n"] == get_settings().tool_retry_attempts  # keyed write: retried


# ---- MCP over Streamable HTTP: the tool server as its own service ------------
def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@pytest.fixture(scope="module")
def order_mcp_http():
    """Serve the Order FastMCP server over Streamable HTTP on a free port and
    point the Order agent at it (mcp_mode=http)."""
    import uvicorn
    from agents.order import mcp_server as tools
    from shared.config import get_settings
    from shared import mcp_client

    port = _free_port()
    app = tools.mcp.streamable_http_app()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    server.install_signal_handlers = lambda: None
    threading.Thread(target=server.run, daemon=True).start()
    deadline = time.time() + 10
    while time.time() < deadline and not server.started:
        time.sleep(0.05)

    prev = {k: os.environ.get(k) for k in ("MCP_MODE", "ORDER_MCP_URL")}
    os.environ["MCP_MODE"] = "http"
    os.environ["ORDER_MCP_URL"] = f"http://127.0.0.1:{port}/mcp"
    get_settings.cache_clear()
    try:
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        mcp_client.close_all()
        for k, v in prev.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        get_settings.cache_clear()
        server.should_exit = True


def test_mcp_http_handshake_and_call(order_mcp_http):
    from shared import mcp_client

    tools = mcp_client.list_tools(order_mcp_http, transport="http")
    assert [t["name"] for t in tools] == ["track_order"]
    assert tools[0]["annotations"]["readOnlyHint"] is True
    info = mcp_client.call_tool(order_mcp_http, "track_order", {"order_id": "4533"},
                                transport="http")
    assert info["item"] == "Mechanical Keyboard"


@pytest.mark.asyncio
async def test_order_agent_resolves_over_mcp_http(order_mcp_http):
    """The agent discovers and calls its tool over the network — the process
    boundary that makes 'only the MCP server touches the DB' physical."""
    from agents.order.agent import handle

    res = await handle("where is my order #4533?", "http-ctx")
    assert res.state == "completed"
    assert res.artifact["order"]["tracking"] == "BD55231"
    assert "keyboard" in res.text.lower()


@pytest.mark.asyncio
async def test_unreachable_tool_server_fails_fast(monkeypatch):
    """A dead MCP server must surface as a quick error (so the agent reports
    'unavailable' itself), not eat the whole delegation budget."""
    from shared import mcp_client
    monkeypatch.setattr(mcp_client, "_CONNECT_TIMEOUT", 2.0)
    dead = f"http://127.0.0.1:{_free_port()}/mcp"
    t0 = time.perf_counter()
    with pytest.raises(RuntimeError):
        await mcp_client.acall_tool(dead, "track_order", {"order_id": "1"}, transport="http")
    assert time.perf_counter() - t0 < 5
    mcp_client.close_all()


@pytest.mark.asyncio
async def test_tool_server_vanishing_mid_session_recovers(order_mcp_http, monkeypatch):
    """Call once, kill the server, call again: the stale session times out fast
    and the next call reconnects once the server is back."""
    from shared import mcp_client
    monkeypatch.setattr(mcp_client, "_TOOL_READ_TIMEOUT", 2.0)
    monkeypatch.setattr(mcp_client, "_CALL_TIMEOUT", 6.0)
    monkeypatch.setattr(mcp_client, "_CONNECT_TIMEOUT", 2.0)
    assert (await mcp_client.acall_tool(order_mcp_http, "track_order", {"order_id": "4533"},
                                        transport="http"))["item"]
    # simulate the server vanishing: drop the session's transport by closing it and
    # pointing the same session object at a dead port
    sess = mcp_client.session_for(order_mcp_http, "http")
    sess.close()
    sess.target = f"http://127.0.0.1:{_free_port()}/mcp"
    t0 = time.perf_counter()
    with pytest.raises(RuntimeError):
        await sess.arun(mcp_client._call_fn("track_order", {"order_id": "4533"}))
    assert time.perf_counter() - t0 < 8
    sess.target = order_mcp_http                     # server "comes back"
    assert (await sess.arun(mcp_client._call_fn("track_order", {"order_id": "4533"})))["item"]
