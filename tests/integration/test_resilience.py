"""Resilience: retry a flaky idempotent tool, degrade gracefully when a peer is
down, and circuit-break a peer that keeps failing (no hangs, no leaked errors)."""
import pytest


@pytest.mark.asyncio
async def test_order_retries_transient_carrier_failure(monkeypatch):
    """A transient carrier blip is retried (idempotent read), not surfaced."""
    from agents.order import agent as order_agent

    calls = {"n": 0}
    real = order_agent.tools.track_order_impl

    def flaky(order_id):
        calls["n"] += 1
        if calls["n"] < 3:
            raise RuntimeError("carrier blip")
        return real(order_id)

    monkeypatch.setattr(order_agent.tools, "track_order_impl", flaky)
    res = await order_agent.handle("where is my order #4533?", "rt-1")
    assert res.state == "completed"
    assert calls["n"] == 3  # failed twice, succeeded on the 3rd attempt


@pytest.mark.asyncio
async def test_order_degrades_when_carrier_down(monkeypatch):
    """Sustained carrier failure -> a clean FAILED, not a leaked exception."""
    monkeypatch.setenv("ORDER_TOOL_FAIL", "1")
    from agents.order.agent import handle

    res = await handle("where is my order #4533?", "rt-2")
    assert res.state == "failed"
    assert "carrier" in res.text.lower()


@pytest.mark.asyncio
async def test_circuit_breaker_opens_for_down_peer():
    """After repeated transport failures Front Desk stops calling the peer."""
    from agents.front_desk import agent as fd
    from shared.a2a_common import register_peer, _REGISTRY

    calls = {"n": 0}

    async def dead(text, ctx):
        calls["n"] += 1
        raise RuntimeError("connection refused")

    register_peer("flaky", dead)
    try:
        threshold = fd._BREAKER.fail_threshold
        for _ in range(threshold):
            r = await fd._delegate("flaky", "x", "cb-1")
            assert r.state == "failed"
        invoked = calls["n"]

        # circuit is now open -> next call is short-circuited (handler NOT invoked)
        r = await fd._delegate("flaky", "x", "cb-1")
        assert r.state == "failed"
        assert "temporarily unavailable" in r.text.lower()
        assert calls["n"] == invoked
    finally:
        _REGISTRY.pop("flaky", None)
        fd._BREAKER.reset()


@pytest.mark.asyncio
async def test_conversation_degrades_when_peer_down(monkeypatch):
    """Whole conversation still produces a reply (no hang) when a peer is down."""
    monkeypatch.setenv("ORDER_TOOL_FAIL", "1")
    import agents.front_desk.main  # noqa: F401  (wires peers in inproc)
    from agents.front_desk.agent import handle_customer

    res = await handle_customer("where is my order #4533?", "cb-conv")
    assert not res.get("waiting_on")
    assert res["reply"]  # got a coherent reply instead of hanging/erroring
