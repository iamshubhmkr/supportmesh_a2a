"""Real A2A over HTTP.

Unlike test_flow.py (which exercises the in-process registry), this boots the
specialist agents as actual uvicorn servers and drives them through the genuine
A2A client + JSON-RPC protocol. This is the path the docker-compose mesh uses,
and the one that was completely non-functional in v1.
"""
from __future__ import annotations

import os
import socket
import threading
import time

import httpx
import pytest


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _serve(app, port: int) -> None:
    import uvicorn

    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None  # off the main thread
    server.run()


def _wait_health(port: int, timeout: float = 20.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if httpx.get(f"http://127.0.0.1:{port}/health", timeout=1).status_code == 200:
                return True
        except Exception:
            pass
        time.sleep(0.2)
    return False


@pytest.fixture(scope="module")
def http_mesh(seeded_db):
    """Boot billing + order + knowledge as real A2A HTTP servers on free ports.

    Saves/restores env + cached settings so the (in-process) tests around it are
    unaffected.
    """
    from shared.config import get_settings

    keys = ("A2A_MODE", "MCP_MODE", "LLM_PROVIDER",
            "BILLING_URL", "ORDER_URL", "KNOWLEDGE_URL")
    saved = {k: os.environ.get(k) for k in keys}

    bport, oport, kport = _free_port(), _free_port(), _free_port()
    os.environ.update({
        "A2A_MODE": "http", "MCP_MODE": "inproc", "LLM_PROVIDER": "mock",
        "BILLING_URL": f"http://127.0.0.1:{bport}",
        "ORDER_URL": f"http://127.0.0.1:{oport}",
        "KNOWLEDGE_URL": f"http://127.0.0.1:{kport}",
    })
    get_settings.cache_clear()
    import agents.front_desk.discovery as disc
    disc._INDEX = None  # force re-discovery over http

    # build apps AFTER env is set — cards read their URL from settings
    from shared.a2a_common import make_app
    from agents.billing.card import card as bcard
    from agents.billing.agent import handle as bhandle
    from agents.order.card import card as ocard
    from agents.order.agent import handle as ohandle
    from agents.knowledge.card import card as kcard
    from agents.knowledge.agent import handle as khandle

    servers = [
        (make_app(bcard(), bhandle), bport),
        (make_app(ocard(), ohandle), oport),
        (make_app(kcard(), khandle), kport),
    ]
    for app, port in servers:
        threading.Thread(target=_serve, args=(app, port), daemon=True).start()
    for _, port in servers:
        assert _wait_health(port), f"agent on port {port} never became healthy"

    yield {"billing": bport, "order": oport, "knowledge": kport}

    for k, v in saved.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    get_settings.cache_clear()
    disc._INDEX = None


@pytest.mark.asyncio
async def test_knowledge_round_trip_over_http(http_mesh):
    """A genuine client->server A2A call returns a completed task + artifact."""
    from shared.a2a_common import call_peer_http
    from shared.config import get_settings

    res = await call_peer_http(get_settings().knowledge_url,
                               "what is your return policy?", "ctx-kn")
    assert res.state == "completed"
    assert res.artifact and res.artifact.get("sources")


@pytest.mark.asyncio
async def test_stream_emits_intermediate_lifecycle_states(http_mesh):
    """We genuinely consume the A2A event stream, not a single response: a task
    passes through working before reaching a terminal state, and on_event fires."""
    from shared.a2a_common import call_peer_http
    from shared.config import get_settings

    seen: list[dict] = []
    res = await call_peer_http(get_settings().knowledge_url,
                               "what is your return policy?", "ctx-stream",
                               on_event=seen.append)
    assert res.state == "completed"
    assert "working" in res.events          # intermediate state observed over the wire
    assert res.events[-1] == "completed"    # terminal arrives last
    assert any(e.get("state") == "working" for e in seen)  # callback fired live


@pytest.mark.asyncio
async def test_flagship_double_charge_over_http(http_mesh):
    """Flagship: parallel billing+order fan-out, INPUT_REQUIRED pause, then resume
    with the card digits — all over the wire (context_id must survive the hop)."""
    from agents.front_desk.agent import handle_customer, _MEM

    ctx = "http-flagship"
    _MEM.clear(ctx)

    t1 = await handle_customer(
        "I was charged twice for order #4521 and it still hasn't shipped.", ctx)
    assert t1["waiting_on"] == "billing"
    assert "last 4 digits" in t1["reply"].lower()
    # Order resolved in the same fan-out: its info must NOT be dropped while Billing pauses
    assert "headphones" in t1["reply"].lower()

    t2 = await handle_customer("sure, it's 4242", ctx)
    assert not t2.get("waiting_on")
    # final reply merges BOTH the refund (billing) and the order status (order)
    assert ("refund" in t2["reply"].lower()) or ("4242" in t2["reply"])
    assert "headphones" in t2["reply"].lower()


@pytest.mark.asyncio
async def test_timeout_cancels_peer_task_over_the_wire(seeded_db):
    """A peer that is too slow gets tasks/cancel: the task ends CANCELED on the
    server (not orphaned in WORKING) and the caller raises TimeoutError."""
    import asyncio
    from shared.a2a_common import make_app, build_card, call_peer_http, is_canceled
    from shared.schemas import DelegationResult

    seen_task: dict = {}

    async def slow(text, ctx):
        # a cooperative handler: notice the cancel between "steps"
        for _ in range(40):
            await asyncio.sleep(0.1)
            if any(is_canceled(t) for t in seen_task.values()):
                return DelegationResult(agent="slow", state="canceled", text="stopped")
        return DelegationResult(agent="slow", state="completed", text="late")

    port = _free_port()
    card = build_card("Slow Agent", "sleeps", f"http://127.0.0.1:{port}",
                      [{"id": "nap", "name": "Nap", "description": "sleeps", "tags": ["slow"]}])
    threading.Thread(target=_serve, args=(make_app(card, slow), port), daemon=True).start()
    assert _wait_health(port)

    events: list[dict] = []
    with pytest.raises(asyncio.TimeoutError):
        await call_peer_http(f"http://127.0.0.1:{port}", "go", "cancel-ctx", timeout=0.6,
                             on_event=events.append)
    assert events and events[-1]["state"] == "canceled"   # the cancel was acknowledged

    # the server-side task is now CANCELED (tasks/get over the wire)
    from a2a.client.client_factory import create_client
    from a2a.client.client import ClientConfig
    from a2a.types import TaskState
    client = await create_client(f"http://127.0.0.1:{port}", ClientConfig(streaming=False,
                                 httpx_client=httpx.AsyncClient()))
    # find the task id from the last working event's stream is not exposed; list tasks instead
    from a2a.types import ListTasksRequest
    tasks = (await client.list_tasks(ListTasksRequest())).tasks
    assert tasks and tasks[-1].status.state == TaskState.TASK_STATE_CANCELED


@pytest.mark.asyncio
async def test_slow_peer_beyond_httpx_default_read_timeout_still_completes(seeded_db):
    """A specialist whose single step takes > 5 s (a real Bedrock call) must not be
    aborted by httpx's default read timeout; the delegation budget is the only limit."""
    import asyncio
    from shared.a2a_common import make_app, build_card, call_peer_http
    from shared.schemas import DelegationResult

    async def slow(text, ctx):
        await asyncio.sleep(6.5)            # longer than httpx's 5 s default, no progress events
        return DelegationResult(agent="slow", state="completed", text="took a while")

    port = _free_port()
    card = build_card("Slow Agent", "sleeps", f"http://127.0.0.1:{port}",
                      [{"id": "nap", "name": "Nap", "description": "sleeps", "tags": ["slow"]}])
    threading.Thread(target=_serve, args=(make_app(card, slow), port), daemon=True).start()
    assert _wait_health(port)
    res = await call_peer_http(f"http://127.0.0.1:{port}", "go", "slow-ctx", timeout=20)
    assert res.state == "completed" and res.text == "took a while"
