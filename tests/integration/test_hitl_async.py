"""Async human-in-the-loop: the operator approval as a second interrupt (with the
customer's pause held, not consumed), delivery of an operator-resumed outcome
on the customer's next turn, concurrent tool execution, and progress streamed
to the task board."""
from __future__ import annotations

import asyncio
import time

import pytest

import agents.front_desk.main  # noqa: F401 - wires peers (inproc)


@pytest.fixture
def low_threshold(monkeypatch):
    from shared.config import get_settings
    monkeypatch.setattr(get_settings(), "refund_approval_threshold_inr", 1000.0)


@pytest.mark.asyncio
async def test_operator_approval_second_interrupt(low_threshold):
    import agents.billing.agent as billing

    ctx = "appr-1"
    t1 = await billing.handle("I was charged twice for order #4521", ctx)
    assert t1.state == "input_required" and "last 4 digits" in t1.text.lower()

    # customer verifies -> the refund now needs Finance: a SECOND pause
    t2 = await billing.handle("4242", ctx)
    assert t2.state == "input_required" and "finance" in t2.text.lower()
    assert ctx in billing.pending_approvals()
    assert billing.pending_approvals()[ctx]["amount_inr"] == 2499.0

    # the customer talks again: their message must NOT be taken as Finance's answer
    t3 = await billing.handle("any update?", ctx)
    assert t3.state == "input_required" and "finance" in t3.text.lower()
    assert ctx in billing.pending_approvals()
    assert billing.tools.find_charges_impl("4521")[1]["status"] == "captured"  # no refund yet

    # Finance approves from the operator console -> the graph completes
    res = await billing.resolve_approval(ctx, True, by="finance-lead")
    assert res.state == "completed" and res.artifact["refund"]["ok"]
    assert ctx not in billing.pending_approvals()

    # the customer's next turn DELIVERS that outcome instead of starting over ...
    t4 = await billing.handle("any update?", ctx)
    assert t4.state == "completed" and "refund" in t4.text.lower()
    assert t4.artifact["refund"]["idempotency_key"] == "refund-chg_1002"
    # ... and only once: after delivery a new turn is a new trajectory
    t5 = await billing.handle("any update?", ctx)
    assert t5.state == "rejected"  # no order number in "any update?"


@pytest.mark.asyncio
async def test_operator_rejection_is_reported_as_rejected(low_threshold):
    import agents.billing.agent as billing

    ctx = "appr-2"
    await billing.handle("charged twice on #4521", ctx)
    await billing.handle("4242", ctx)
    res = await billing.resolve_approval(ctx, False, by="finance-lead", note="suspected fraud")
    assert res.state == "rejected" and "finance" in res.text.lower()
    assert billing.tools.find_charges_impl("4521")[1]["status"] == "captured"


@pytest.mark.asyncio
async def test_resolve_without_pending_approval_raises():
    import agents.billing.agent as billing
    with pytest.raises(LookupError):
        await billing.resolve_approval("nope", True)


@pytest.mark.asyncio
async def test_front_desk_end_to_end_with_operator_approval(low_threshold):
    """The customer sees 'awaiting Finance approval', Order's ETA is still carried
    across the whole pause, and the merged reply lands once Finance approves."""
    from agents.front_desk.agent import handle_customer
    import agents.billing.agent as billing

    ctx = "appr-fd"
    t1 = await handle_customer("I was charged twice for order #4521 and it still hasn't shipped.", ctx)
    assert t1["waiting_on"] == "billing"
    t2 = await handle_customer("it's 4242", ctx)
    assert t2["waiting_on"] == "billing" and "finance" in t2["reply"].lower()
    await billing.resolve_approval(ctx, True, by="finance-lead")
    t3 = await handle_customer("any news?", ctx)
    assert not t3.get("waiting_on")
    assert "refund" in t3["reply"].lower() and "headphones" in t3["reply"].lower()


@pytest.mark.asyncio
async def test_unguarded_tool_calls_run_concurrently():
    """Two tool calls in one model turn overlap in time (asyncio.gather)."""
    from shared.llm_client import LLMResponse, ToolCall, register_mock_policy
    from shared.tool_agent import ToolAgentSpec, build_tool_agent, arun_turn, last_tool_result, REPORT_TOOL

    class SlowBackend:
        mode = "inproc"

        async def alist_tools(self):
            return [{"name": n, "description": "", "input_schema": {"type": "object"},
                     "annotations": {"readOnlyHint": True}} for n in ("a", "b")]

        async def acall(self, name, arguments):
            await asyncio.sleep(0.1)
            return {"tool": name}

    def policy(system, messages, tools):
        if last_tool_result(messages) is None:
            return LLMResponse(tool_calls=[ToolCall(id="1", name="a"), ToolCall(id="2", name="b")])
        return LLMResponse(tool_calls=[ToolCall(id="3", name=REPORT_TOOL,
                                                arguments={"status": "completed", "summary": "done"})])

    register_mock_policy("par", policy)
    spec = ToolAgentSpec(agent="par", system="s", backend=SlowBackend())
    graph = build_tool_agent(spec)
    t0 = time.perf_counter()
    res = await arun_turn(graph, spec, "go", "par-1")
    elapsed = time.perf_counter() - t0
    assert res.state == "completed"
    assert elapsed < 0.18, f"tools ran sequentially ({elapsed:.2f}s)"


@pytest.mark.asyncio
async def test_progress_streams_to_task_board():
    """Front Desk's board receives 'working' events with the tool being called
    while the specialist is still running (inproc path)."""
    from agents.front_desk.agent import handle_customer, subscribe_events, unsubscribe_events

    events: list[dict] = []
    subscribe_events("prog-1", events.append)
    try:
        await handle_customer("where is my order #4533?", "prog-1")
    finally:
        unsubscribe_events("prog-1")
    working = [e for e in events if e.get("state") == "working" and e.get("text")]
    assert any("track_order" in e["text"] for e in working), events
    assert events[-1]["state"] == "completed"


@pytest.mark.asyncio
async def test_pending_approvals_survive_billing_restart(low_threshold):
    """The approval pause lives in the Redis checkpoint, so a rebuilt Billing
    (fresh process memory, same Redis) still lists it and can resolve it."""
    import fakeredis
    import agents.billing.agent as billing
    from shared import tool_agent
    from shared.checkpoint import RedisPickleSaver
    from shared.tool_agent import build_tool_agent

    fake = fakeredis.FakeStrictRedis()
    ctx = "appr-restart"
    g1 = build_tool_agent(billing._SPEC, checkpointer=RedisPickleSaver(fake, "t:ckpt"))
    await tool_agent.arun_turn(g1, billing._SPEC, "charged twice on #4521", ctx)
    r = await tool_agent.arun_turn(g1, billing._SPEC, "4242", ctx)
    assert r.state == "input_required" and "finance" in r.text.lower()

    tool_agent._AWAITING.pop("billing", None)          # "restart": registry gone
    g2 = build_tool_agent(billing._SPEC, checkpointer=RedisPickleSaver(fake, "t:ckpt"))
    assert ctx in tool_agent.pending_approvals(billing._SPEC, g2)
    res = await tool_agent.resolve_approval(g2, billing._SPEC, ctx, True, by="finance-lead")
    assert res.state == "completed" and res.artifact["refund"]["ok"]
