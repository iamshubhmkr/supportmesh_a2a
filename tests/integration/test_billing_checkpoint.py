"""Billing as a checkpointed LangGraph with a human-in-the-loop interrupt().

Exercises the agent in isolation: the verification pause is a real graph interrupt
resumed from the checkpointer (thread_id = context_id), not a hand-rolled flag.
"""
import pytest

from agents.billing.agent import handle


@pytest.mark.asyncio
async def test_interrupt_then_resume_refunds():
    t1 = await handle("I was charged twice for order #4521", "bc-1")
    assert t1.state == "input_required"
    assert "last 4 digits" in t1.text.lower()

    # resume the SAME context -> the graph continues from the checkpoint and refunds
    t2 = await handle("it's 4242", "bc-1")
    assert t2.state == "completed"
    assert t2.artifact and t2.artifact["refund"]["ok"]


@pytest.mark.asyncio
async def test_wrong_digits_are_rejected():
    t1 = await handle("I was charged twice for order #4521", "bc-2")
    assert t1.state == "input_required"

    t2 = await handle("0000", "bc-2")
    assert t2.state == "rejected"
    assert "match" in t2.text.lower()


@pytest.mark.asyncio
async def test_no_duplicate_completes_without_pausing():
    res = await handle("please check the charges on order #4490", "bc-3")
    assert res.state == "completed"
    assert "no duplicate" in res.text.lower()
