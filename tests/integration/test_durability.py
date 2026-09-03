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
        from shared.tool_agent import build_tool_agent
        return build_tool_agent(billing._SPEC,
                                checkpointer=RedisPickleSaver(redis_client, "test:ckpt"))

    from shared.tool_agent import run_turn
    ctx = "durability-billing"
    cfg = {"configurable": {"thread_id": ctx}}

    # turn 1: the model calls find_charges, decides to refund, and the guard pauses
    # the graph at interrupt() -> the checkpoint (incl. the tool trajectory) hits Redis
    t1 = run_turn(graph_on(fake), billing._SPEC, "charged twice for order #4521", ctx)
    assert t1.state == "input_required"

    # one key PER THREAD, with a TTL (an idle conversation expires; no ever-growing blob)
    keys = [k.decode() for k in fake.keys("test:ckpt:thread:*")]
    assert keys == [f"test:ckpt:thread:{ctx}"]
    assert 0 < fake.ttl(keys[0]) <= 86400

    # RESTART: a brand-new graph + saver, same Redis -> resume from the checkpoint
    revived = graph_on(fake)
    assert revived.get_state(cfg).interrupts, "pause must be restored from Redis"
    t2 = run_turn(revived, billing._SPEC, "it's 4242", ctx)
    assert t2.state == "completed"
    assert t2.artifact and "refund" in t2.artifact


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
