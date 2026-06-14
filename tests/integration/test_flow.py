"""End-to-end flagship scenario, fully in-process (a2a_mode=inproc, mock LLM)."""
import pytest

# importing main wires peer registration + the graph
import agents.front_desk.main  # noqa: F401
from agents.front_desk.agent import handle_customer


@pytest.mark.asyncio
async def test_double_charge_scenario_negotiates_then_refunds():
    ctx = "case-1"
    # turn 1: the flagship message -> billing + order in parallel
    turn1 = await handle_customer(
        "I was charged twice for order #4521 and it still hasn't shipped.", ctx)
    assert turn1["waiting_on"] == "billing"            # billing paused for verification
    assert "last 4 digits" in turn1["reply"].lower()

    # turn 1 reply already carries the Order status alongside Billing's question
    assert "headphones" in turn1["reply"].lower()

    # turn 2: customer provides the card digits -> refund completes, merged with ETA
    turn2 = await handle_customer("sure, it's 4242", ctx)
    assert turn2.get("waiting_on") in (None, "")
    assert "refund" in turn2["reply"].lower() or "4242" in turn2["reply"]
    assert "headphones" in turn2["reply"].lower()   # order info merged into final reply


@pytest.mark.asyncio
async def test_order_status_only():
    res = await handle_customer("where is my order #4533?", "case-2")
    assert res["waiting_on"] in (None, "")
    assert "order" in res["departments"]


@pytest.mark.asyncio
async def test_policy_question_routes_to_knowledge():
    res = await handle_customer("what is your return policy?", "case-3")
    assert "knowledge" in res["departments"]
