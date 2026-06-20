"""CI gate: the full scenario harness must pass on the mock provider (zero spend).

This turns evals/run_e2e.py into a guardrail — a routing/merge/degradation
regression fails the build, not just the demo.
"""
import pytest

from evals.run_e2e import run_all


@pytest.mark.asyncio
async def test_eval_scenarios_pass_on_mock():
    m = await run_all(reseed=False)  # run_scenario reseeds per scenario

    assert m.scenarios >= 15
    assert m.check_rate == 1.0          # every explicit expectation met
    assert m.routing_accuracy == 1.0
    assert m.resolution_rate == 1.0
    assert m.degradation_rate == 1.0    # agent-down scenarios resolve gracefully
    # degradation scenarios are (correctly) judged "not fully resolved", so < 100%
    assert m.judged_success >= 0.8
