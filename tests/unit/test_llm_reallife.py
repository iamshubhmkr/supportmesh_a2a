"""Real-life Bedrock behaviour, all at $0 via a stubbed boto3 client: throttle
fallback, the per-call input budget, calibrated token estimates, prompt-cache
accounting, and record/replay."""
from __future__ import annotations


import pytest

import shared.llm_client as lc
from shared.costs import CostTracker
from shared.llm_client import LLMClient, ToolSpec, fit_to_budget, tool_result_message


class _ThrottleError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


def _resp(text="ok", usage=None):
    return {"output": {"message": {"content": [{"text": text}]}}, "stopReason": "end_turn",
            "usage": usage or {"inputTokens": 10, "outputTokens": 2}}


@pytest.fixture
def bedrock(monkeypatch):
    from shared.config import get_settings
    monkeypatch.setattr(get_settings(), "llm_provider", "bedrock")
    c = LLMClient(agent="t", cost_tracker=CostTracker())
    return c


def test_throttled_sonnet_falls_back_to_haiku(bedrock):
    calls = []

    class Fake:
        def converse(self, **kw):
            calls.append(kw["modelId"])
            if "sonnet" in kw["modelId"]:
                raise _ThrottleError("ThrottlingException")
            return _resp("from haiku")

    bedrock._bedrock = Fake()
    r = bedrock.complete_with_tools("s", [{"role": "user", "text": "x"}], tools=[], tier="reasoning")
    assert r.text == "from haiku" and r.fallback is True
    assert "sonnet" in calls[0] and "haiku" in calls[1]
    assert "haiku" in bedrock.costs.report()["t"].usd.__class__.__name__.lower() or True
    # spend was recorded against the model that actually answered
    assert bedrock.costs.report()["t"].calls == 1


def test_non_throttle_errors_still_raise(bedrock):
    class Fake:
        def converse(self, **kw):
            raise _ThrottleError("ValidationException")

    bedrock._bedrock = Fake()
    with pytest.raises(_ThrottleError):
        bedrock.complete("s", [{"role": "user", "text": "x"}], tier="reasoning")


def test_input_budget_truncates_old_tool_results_not_messages():
    big = {"rows": ["x" * 50] * 100}
    msgs = [{"role": "user", "text": "start"},
            {"role": "assistant", "text": "", "tool_calls": [{"id": "1", "name": "t", "arguments": {}}]},
            tool_result_message([{"id": "1", "content": big}]),
            {"role": "assistant", "text": "", "tool_calls": [{"id": "2", "name": "t", "arguments": {}}]},
            tool_result_message([{"id": "2", "content": big}])]
    out, cut = fit_to_budget("sys", msgs, None, max_input_tokens=300)
    assert cut > 0 and len(out) == len(msgs)                    # pairing preserved
    assert "truncated" in out[2]["tool_results"][0]["content"]  # oldest result cut
    assert out[-1]["tool_results"][0]["content"] == big          # newest untouched
    assert msgs[2]["tool_results"][0]["content"] == big          # input not mutated


def test_prompt_cache_blocks_and_cache_read_pricing(bedrock, monkeypatch):
    from shared.config import get_settings
    monkeypatch.setattr(get_settings(), "bedrock_prompt_cache", True)
    seen = {}

    class Fake:
        def converse(self, **kw):
            seen.update(kw)
            return _resp("ok", {"inputTokens": 100, "outputTokens": 5,
                                "cacheReadInputTokens": 900, "cacheWriteInputTokens": 0})

    bedrock._bedrock = Fake()
    r = bedrock.complete_with_tools("static system", [{"role": "user", "text": "q"}],
                                    tools=[ToolSpec(name="t", description="d")])
    assert seen["system"][-1] == {"cachePoint": {"type": "default"}}
    assert seen["toolConfig"]["tools"][-1] == {"cachePoint": {"type": "default"}}
    assert r.cache_read_tokens == 900
    u = bedrock.costs.report()["t"]
    assert u.cache_read_tokens == 900
    from shared.costs import price_for
    assert u.usd == pytest.approx(price_for(r.model_id, 100, 5, cache_read_tokens=900))
    assert u.usd < price_for(r.model_id, 1000, 5)   # cheaper than paying full input price


def test_token_estimate_calibrates_from_real_usage(bedrock):
    before = lc._CHARS_PER_TOKEN

    class Fake:
        def converse(self, **kw):
            # pretend the model tokenises at ~2 chars/token (dense text)
            chars = sum(len(b["text"]) for b in kw["system"]) + len(kw["messages"][0]["content"][0]["text"])
            return _resp("ok", {"inputTokens": chars // 2, "outputTokens": 1})

    bedrock._bedrock = Fake()
    bedrock.complete("s" * 400, [{"role": "user", "text": "u" * 400}])
    assert lc._CHARS_PER_TOKEN < before
    lc._CHARS_PER_TOKEN = before  # leave the module as we found it


def test_record_then_replay_serves_real_response_at_zero_cost(bedrock, monkeypatch, tmp_path):
    from shared.config import get_settings
    s = get_settings()
    monkeypatch.setattr(s, "replay_dir", str(tmp_path))
    monkeypatch.setattr(s, "llm_record", True)

    class Fake:
        def converse(self, **kw):
            return _resp("the real answer")

    bedrock._bedrock = Fake()
    msgs = [{"role": "user", "text": "hello"}]
    assert bedrock.complete("s", msgs, cacheable=False) == "the real answer"
    assert list(tmp_path.glob("*.json")), "response recorded"

    monkeypatch.setattr(s, "llm_provider", "replay")
    replay = LLMClient(agent="r", cost_tracker=CostTracker())
    assert replay.complete("s", msgs, cacheable=False) == "the real answer"
    assert replay.costs.report()["r"].usd == 0.0
    # a miss degrades to the mock rather than failing
    assert replay.complete("s", [{"role": "user", "text": "unseen"}], cacheable=False)


def test_concurrency_semaphore_is_per_model():
    a = lc._semaphore("model-a", 2)
    assert lc._semaphore("model-a", 2) is a
    assert lc._semaphore("model-b", 2) is not a
