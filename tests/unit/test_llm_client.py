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


def test_cache_backend_redis_wires_default_client(monkeypatch):
    """CACHE_BACKEND=redis must wire the L1 cache + Redis cost counters into a bare
    LLMClient() — this is what makes `make costs` and the cross-service budget
    breaker true in compose, where no call site passes a client explicitly."""
    import fakeredis
    import shared.llm_client as lc
    import shared.redis_util as ru

    fake = fakeredis.FakeStrictRedis()
    monkeypatch.setattr(lc, "_DEFAULT_REDIS", None)          # fresh tri-state
    monkeypatch.setattr(get_settings(), "cache_backend", "redis")
    monkeypatch.setattr(ru, "redis_or_none", lambda url, timeout=1.0, feature="": fake)

    c1 = LLMClient(agent="wired")
    assert c1._redis is fake
    out1 = c1.complete(system="say hi", messages=[{"role": "user", "text": "hello"}])

    # a second bare instance shares the same Redis: identical prompt = cache hit
    c2 = LLMClient(agent="wired")
    out2 = c2.complete(system="say hi", messages=[{"role": "user", "text": "hello"}])
    assert out2 == out1
    assert fake.keys("llm:*"), "response should be cached in Redis"

    counters = fake.hgetall("costs:wired")
    assert int(counters[b"calls"]) == 1, "cache hit must not re-record spend"


def test_cache_backend_memory_stays_infra_free(monkeypatch):
    import shared.llm_client as lc
    monkeypatch.setattr(lc, "_DEFAULT_REDIS", None)
    c = LLMClient(agent="t")
    assert c._redis is None  # default: no connection attempt, no infra dependency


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
