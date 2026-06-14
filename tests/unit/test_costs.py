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
