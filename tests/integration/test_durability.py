"""Durable state: a mid-negotiation pause must survive a service restart.

Both halves of the flagship pause are exercised against fakeredis:
  * Billing's interrupt() checkpoint (shared/checkpoint.py RedisPickleSaver)
  * Front Desk's waiting_on/prior_results memory (_ConversationMemory)

"Restart" = build a brand-new saver/store instance backed by the same Redis and
prove the resumed turn still works. No real infra needed.
"""
from __future__ import annotations

import fakeredis
import pytest

import agents.front_desk.main  # noqa: F401 - registers peers (inproc)


@pytest.mark.asyncio
async def test_billing_interrupt_survives_restart():
    import agents.billing.agent as billing
    from shared.checkpoint import RedisPickleSaver

    fake = fakeredis.FakeStrictRedis()

    def graph_on(redis_client):
        from langgraph.graph import StateGraph, START, END
        g = StateGraph(billing.BState)
        g.add_node("parse_order", billing.parse_order)
        g.add_node("investigate", billing.investigate)
        g.add_edge(START, "parse_order")
        g.add_edge("parse_order", "investigate")
        g.add_edge("investigate", END)
        return g.compile(checkpointer=RedisPickleSaver(redis_client, "test:ckpt"))

    ctx = "durability-billing"
    cfg = {"configurable": {"thread_id": ctx}}

    # turn 1: duplicate found -> graph pauses at interrupt(), checkpoint hits Redis
    out = graph_on(fake).invoke(
        {"text": "charged twice for order #4521", "context_id": ctx}, cfg)
    assert out.get("__interrupt__"), "expected the verification pause"

    # RESTART: a brand-new graph + saver, same Redis -> resume from the checkpoint
    from langgraph.types import Command
    revived = graph_on(fake)
    assert revived.get_state(cfg).next, "pause must be restored from Redis"
    out2 = revived.invoke(Command(resume="it's 4242"), cfg)
    assert out2["result"].state == "completed"
    assert out2["result"].artifact and "refund" in out2["result"].artifact


@pytest.mark.asyncio
async def test_front_desk_memory_survives_restart(monkeypatch):
    import agents.front_desk.agent as fd

    fake = fakeredis.FakeStrictRedis()

    def redis_backed_memory():
        mem = fd._ConversationMemory()
        mem._tried, mem._redis = True, fake
        return mem

    ctx = "durability-fd"
    monkeypatch.setattr(fd, "_MEM", redis_backed_memory())

    t1 = await fd.handle_customer(
        "I was charged twice for order #4521 and it still hasn't shipped.", ctx)
    assert t1["waiting_on"] == "billing"
    assert fake.get(f"fd:mem:{ctx}"), "pause state must be in Redis"

    # RESTART Front Desk: fresh memory store, same Redis. The resumed turn must
    # still know billing is waiting AND still merge Order's carried-over result.
    monkeypatch.setattr(fd, "_MEM", redis_backed_memory())
    t2 = await fd.handle_customer("sure, it's 4242", ctx)
    assert not t2.get("waiting_on")
    assert "headphones" in t2["reply"].lower()   # Order's ETA survived the restart
