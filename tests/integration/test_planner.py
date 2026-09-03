"""Front Desk as a planner: typed plans from the discovered catalog, dependency-
aware waves (independent steps in parallel, dependent steps after, with the
dependency's answer attached), one replan round on a rejection, and windowed
conversation memory with a token budget."""
from __future__ import annotations

import asyncio

import pytest

import agents.front_desk.main  # noqa: F401 - wires peers (inproc)
from agents.front_desk import agent as fd
from shared.a2a_common import register_peer, _REGISTRY
from shared.llm_client import LLMResponse, ToolCall, register_mock_policy
from shared.schemas import DelegationResult


def _plan_response(steps: list[dict]) -> LLMResponse:
    return LLMResponse(tool_calls=[ToolCall(id="p", name="emit_plan", arguments={"steps": steps})])


@pytest.fixture
def scripted_planner():
    """Register a scripted Front Desk plan for the test, then restore the default
    (catalog-driven) mock. Only the *planner* is scripted; peers are real."""
    holder: dict = {}

    def policy(system, messages, tools):
        if "delegation plan" in system.lower() and "plan" in holder:
            # a replan (results present) adds nothing
            if "results so far" in messages[-1].get("text", "").lower():
                return _plan_response([])
            return _plan_response(holder["plan"])
        return None

    register_mock_policy("front_desk", policy)
    yield holder
    register_mock_policy("front_desk", lambda *_: None)


@pytest.mark.asyncio
async def test_plan_is_typed_and_exposed():
    res = await fd.handle_customer("where is my order #4533?", "plan-1")
    assert res["plan"] and res["plan"][0]["department"] == "order"
    assert res["plan"][0]["depends_on"] == []
    assert res["departments"] == ["order"]


@pytest.mark.asyncio
async def test_dependent_step_runs_after_and_sees_the_dependency(scripted_planner):
    """order first, then billing WITH order's answer attached: the wave executor
    honours depends_on and forwards the upstream result as context."""
    seen: dict = {}

    async def billing_spy(text, ctx):
        seen["billing_request"] = text
        return DelegationResult(agent="billing", state="completed", text="no duplicate")

    order_started = asyncio.Event()

    async def order_slow(text, ctx):
        await asyncio.sleep(0.05)
        order_started.set()
        return DelegationResult(agent="order", state="completed", text="packed, not shipped")

    real_b, real_o = _REGISTRY["billing"], _REGISTRY["order"]
    register_peer("billing", billing_spy)
    register_peer("order", order_slow)
    scripted_planner["plan"] = [
        {"department": "order", "request": "status of #4521", "depends_on": []},
        {"department": "billing", "request": "refund #4521 if unshipped", "depends_on": ["order"]},
    ]
    try:
        res = await fd.handle_customer("refund #4521 if it hasn't shipped", "plan-2")
        assert order_started.is_set()
        assert "Context from order: packed, not shipped" in seen["billing_request"]
        assert [r["agent"] for r in res["results"]] == ["order", "billing"]
    finally:
        register_peer("billing", real_b)
        register_peer("order", real_o)


@pytest.mark.asyncio
async def test_independent_steps_run_in_parallel(scripted_planner):
    """Two independent steps overlap in time (both in flight before either ends)."""
    in_flight = {"n": 0, "max": 0}

    async def slow(name):
        async def h(text, ctx):
            in_flight["n"] += 1
            in_flight["max"] = max(in_flight["max"], in_flight["n"])
            await asyncio.sleep(0.05)
            in_flight["n"] -= 1
            return DelegationResult(agent=name, state="completed", text=f"{name} ok")
        return h

    real_b, real_o = _REGISTRY["billing"], _REGISTRY["order"]
    register_peer("billing", await slow("billing"))
    register_peer("order", await slow("order"))
    scripted_planner["plan"] = [
        {"department": "billing", "request": "x", "depends_on": []},
        {"department": "order", "request": "y", "depends_on": []},
    ]
    try:
        await fd.handle_customer("x and y for #4490", "plan-3")
        assert in_flight["max"] == 2
    finally:
        register_peer("billing", real_b)
        register_peer("order", real_o)


@pytest.mark.asyncio
async def test_rejection_triggers_one_replan_round(scripted_planner, monkeypatch):
    """billing rejects (no order number) -> the planner gets a second look with
    the results in hand. Scripted: the replan returns nothing new, so the turn
    still resolves — and the graph took exactly two planner calls."""
    calls = {"n": 0}
    orig = fd._plan_with

    def counting(*a, **k):
        calls["n"] += 1
        return orig(*a, **k)

    monkeypatch.setattr(fd, "_plan_with", counting)
    scripted_planner["plan"] = [{"department": "billing", "request": "refund me", "depends_on": []}]
    res = await fd.handle_customer("refund me", "plan-4")
    assert res["results"][0]["state"] == "rejected"
    assert calls["n"] == 2
    assert not res.get("waiting_on") and res["reply"]


@pytest.mark.asyncio
async def test_memory_window_and_summary(monkeypatch):
    """History is kept within MEMORY_TOKEN_BUDGET; trimmed turns are folded into
    a summary, and both feed the next plan as conversation context."""
    from shared.config import get_settings
    monkeypatch.setattr(get_settings(), "memory_token_budget", 40)
    ctx = "mem-1"
    await fd.handle_customer("where is my order #4533?", ctx)
    await fd.handle_customer("and what about order #4490?", ctx)
    mem = fd._MEM.get(ctx)
    assert mem["history"], "recent turns retained"
    assert sum(fd._approx_tokens(t["text"]) for t in mem["history"]) <= 40
    assert mem["summary"], "older turns were summarised, not dropped"
    block = fd._MEM.context_block(ctx)
    assert "summary" in block.lower() and "user:" in block
