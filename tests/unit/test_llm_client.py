import pytest
from shared.config import get_settings
from shared.llm_client import LLMClient, BudgetExceeded, _mock_complete


def test_mock_routing_classify():
    out, _, _ = _mock_complete("Classify and route this", [{"role": "user", "text": "refund my charge"}], "haiku")
    assert "billing" in out


def test_complete_mock_returns_text():
    c = LLMClient(agent="t")
    out = c.complete(system="say hi", messages=[{"role": "user", "text": "hello"}])
    assert isinstance(out, str) and out


def test_tier_selects_model():
    c = LLMClient(agent="t")
    fast = c.complete(system="x", messages=[{"role": "user", "text": "a"}], tier="fast")
    reason = c.complete(system="x", messages=[{"role": "user", "text": "a"}], tier="reasoning")
    assert "haiku" in fast and "sonnet" in reason


def test_budget_breaker_only_trips_on_paid_calls(monkeypatch):
    # mock provider never trips the breaker (it's free)
    c = LLMClient(agent="t")
    for _ in range(50):
        c.complete(system="x", messages=[{"role": "user", "text": "y"}])
    # simulate a paid provider over budget
    s = get_settings()
    monkeypatch.setattr(s, "llm_provider", "bedrock")
    monkeypatch.setattr(c.costs, "session_usd", lambda *a, **k: s.max_session_usd + 1)
    with pytest.raises(BudgetExceeded):
        c.complete(system="x", messages=[{"role": "user", "text": "y"}])
