from shared.costs import CostTracker, price_for


def test_price_zero_for_mock():
    assert price_for("mock-model", 1000, 1000) == 0.0


def test_price_positive_for_haiku():
    assert price_for("anthropic.claude-3-5-haiku", 1_000_000, 1_000_000) > 0


def test_tracker_accumulates():
    t = CostTracker()
    t.record("billing", "haiku", 1000, 500)
    t.record("billing", "haiku", 1000, 500)
    rep = t.report()
    assert rep["billing"].calls == 2
    assert rep["billing"].in_tokens == 2000


def test_session_spend_is_isolated_per_session():
    t = CostTracker()
    t.record("billing", "haiku", 1_000_000, 1_000_000, session="conv-a")
    assert t.session_usd("conv-a") > 0
    assert t.session_usd("conv-b") == 0.0  # a different conversation is unaffected


def test_reset_session_clears_only_that_session():
    t = CostTracker()
    t.record("billing", "haiku", 1_000_000, 0, session="conv-a")
    t.record("billing", "haiku", 1_000_000, 0, session="conv-b")
    t.reset_session("conv-a")
    assert t.session_usd("conv-a") == 0.0
    assert t.session_usd("conv-b") > 0.0


def test_session_counters_excluded_from_agent_report():
    t = CostTracker()
    t.record("billing", "haiku", 100, 100, session="conv-a")
    assert set(t.report()) == {"billing"}  # no 'session:*' leaks into the report
