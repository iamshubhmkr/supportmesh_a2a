"""Single chokepoint for all LLM access.

Responsibilities (all enforced here so agent code stays clean):
  * model routing  -> tier="fast" (Haiku) | tier="reasoning" (Sonnet)
  * provider switch -> "mock" (offline, deterministic) | "bedrock" (Converse API)
  * L1 cache       -> Redis (or in-memory) keyed by hash(model, system, messages)
  * budget breaker -> raises BudgetExceeded BEFORE a paid call past MAX_SESSION_USD
  * cost tracking  -> records tokens/USD per agent via CostTracker

INTERVIEW NOTE: no agent calls boto3 directly. One module owns cost + routing,
so "how do you control spend across a multi-agent system?" has a code answer.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from shared.config import Settings, get_settings
from shared.costs import CostTracker, GLOBAL_SESSION, price_for


class BudgetExceeded(RuntimeError):
    """Raised before a paid LLM call when the session cost cap is hit."""


def _cache_key(model_id: str, system: str, messages: list[dict],
               max_tokens: int = 1024, temperature: float = 0.2) -> str:
    # include max_tokens + temperature so calls that differ only in those params
    # don't collide on the same cache entry.
    blob = json.dumps([model_id, system, messages, max_tokens, temperature],
                      sort_keys=True, default=str)
    return "llm:" + hashlib.sha256(blob.encode()).hexdigest()


def _estimate_usd(model_id: str, system: str, messages: list[dict], max_tokens: int) -> float:
    """Conservative pre-call cost estimate: count the prompt (~4 chars/token) and
    assume the full max_tokens of output."""
    in_chars = len(system) + sum(len(m.get("text", "")) for m in messages)
    return price_for(model_id, in_chars // 4, max_tokens)


def _set_attr(sp, key: str, value) -> None:
    """Set a span attribute if tracing is active (sp is None when it isn't)."""
    if sp is not None:
        try:
            sp.set_attribute(key, value)
        except Exception:
            pass


def session_cost(session: str, redis_client=None) -> float:
    """Total USD spent so far in a budget session (e.g. a conversation's context_id),
    read from the same shared counter the budget breaker uses."""
    s = get_settings()
    return _default_tracker(s, redis_client or _default_redis(s)).session_usd(session)


_SHARED_TRACKER: CostTracker | None = None

# tri-state: None = not attempted yet; False = attempted and unreachable (don't
# re-pay the connect timeout on every LLM call); a client = connected.
_DEFAULT_REDIS: Any = None


def _default_redis(settings: Settings):
    """Process-wide Redis client for the LLM layer when CACHE_BACKEND=redis.

    WHY: without this, the L1 cache and the Redis cost counters were dead code in
    the running mesh — every agent constructed LLMClient() bare, spend stayed in
    process memory, and `make costs` read an empty Redis after a live demo. Same
    try-once-then-degrade pattern as the task store."""
    global _DEFAULT_REDIS
    if settings.cache_backend != "redis":
        return None
    if _DEFAULT_REDIS is None:
        from shared.redis_util import redis_or_none
        _DEFAULT_REDIS = redis_or_none(settings.redis_url, feature="llm") or False
    return _DEFAULT_REDIS or None


def _default_tracker(settings: Settings, redis_client) -> CostTracker:
    """A process-shared CostTracker so per-session spend AGGREGATES across the many
    short-lived LLMClient instances in one conversation (each graph node makes one).
    With Redis it's shared via Redis; in memory mode it's a singleton."""
    if redis_client is not None:
        return CostTracker(redis_client, ttl_seconds=settings.budget_window_seconds)
    global _SHARED_TRACKER
    if _SHARED_TRACKER is None:
        _SHARED_TRACKER = CostTracker(ttl_seconds=settings.budget_window_seconds)
    return _SHARED_TRACKER


class LLMClient:
    def __init__(self, agent: str, settings: Settings | None = None,
                 redis_client=None, cost_tracker: CostTracker | None = None,
                 session: str | None = None):
        self.agent = agent
        self.s = settings or get_settings()
        # the budget session: defaults to a single global rolling window, but a
        # caller can pass a context_id to get a per-conversation budget.
        self.session = session or GLOBAL_SESSION
        # explicit redis_client wins (tests); otherwise CACHE_BACKEND=redis wires
        # the shared client so cache + counters + budget span all agent processes.
        self._redis = redis_client if redis_client is not None else _default_redis(self.s)
        self.costs = cost_tracker or _default_tracker(self.s, self._redis)
        self._bedrock = None  # lazily created boto3 client

    # ---- public API ---------------------------------------------------------
    def complete(self, system: str, messages: list[dict], tier: str = "fast",
                 max_tokens: int = 1024, temperature: float = 0.2) -> str:
        """Return assistant text. `messages` = [{"role": "...", "text": "..."}]."""
        from shared.telemetry import span

        model_id = self.s.model_reason if tier == "reasoning" else self.s.model_fast
        # GenAI semantic-convention span attributes (visible in Jaeger).
        with span("llm.complete", **{
            "gen_ai.operation.name": "chat",
            "gen_ai.system": self.s.llm_provider,
            "gen_ai.request.model": model_id,
            "supportmesh.agent": self.agent,
        }) as sp:
            # 1) cache (deterministic prompts only benefit, but safe for all)
            ck = _cache_key(model_id, system, messages, max_tokens, temperature)
            cached = self._cache_get(ck)
            if cached is not None:
                _set_attr(sp, "supportmesh.cache_hit", True)
                return cached
            _set_attr(sp, "supportmesh.cache_hit", False)

            # 2) dispatch
            if self.s.llm_provider == "mock":
                text, ti, to = _mock_complete(system, messages, model_id)
            else:
                # 3) budget breaker — only guards real spend. Estimate this call's
                # cost and refuse BEFORE spending if it would cross the cap (so the
                # crossing call can't slip through, unlike a purely after-the-fact check).
                spent = self.costs.session_usd(self.session)
                estimate = _estimate_usd(model_id, system, messages, max_tokens)
                if spent + estimate >= self.s.max_session_usd:
                    raise BudgetExceeded(
                        f"session '{self.session}' spend {spent:.4f} + est {estimate:.4f} "
                        f">= cap {self.s.max_session_usd}"
                    )
                text, ti, to = self._bedrock_complete(model_id, system, messages,
                                                       max_tokens, temperature)

            # mock makes no real spend, so it must record $0 (keeps `make costs`
            # honest); token counts are still recorded for visibility.
            price_model = "mock" if self.s.llm_provider == "mock" else model_id
            usd = self.costs.record(self.agent, price_model, ti, to, session=self.session)
            _set_attr(sp, "gen_ai.usage.input_tokens", ti)
            _set_attr(sp, "gen_ai.usage.output_tokens", to)
            _set_attr(sp, "supportmesh.cost_usd", usd)
            self._cache_set(ck, text)
            return text

    async def acomplete(self, system: str, messages: list[dict], tier: str = "fast",
                        max_tokens: int = 1024, temperature: float = 0.2) -> str:
        """complete() off the event loop.

        WHY: boto3 and the Redis cache are blocking, but A2A handlers are async —
        a live Bedrock call would stall the whole service's event loop for seconds
        (async-first rule). to_thread copies contextvars, so the llm.complete span
        stays in the caller's trace."""
        import asyncio
        return await asyncio.to_thread(self.complete, system, messages, tier=tier,
                                       max_tokens=max_tokens, temperature=temperature)

    # ---- cache helpers ------------------------------------------------------
    def _cache_get(self, key: str) -> str | None:
        if self._redis is None:
            return None
        v = self._redis.get(key)
        return v.decode() if isinstance(v, bytes) else v

    def _cache_set(self, key: str, value: str) -> None:
        if self._redis is None:
            return
        self._redis.set(key, value, ex=self.s.cache_ttl_seconds)

    # ---- bedrock ------------------------------------------------------------
    def _bedrock_complete(self, model_id, system, messages, max_tokens, temperature):
        if self._bedrock is None:
            import boto3  # imported lazily so offline/mock needs no boto3
            self._bedrock = boto3.client("bedrock-runtime", region_name=self.s.aws_region)
        conv = [{"role": m["role"], "content": [{"text": m["text"]}]} for m in messages]
        resp = self._bedrock.converse(
            modelId=model_id,
            system=[{"text": system}] if system else [],
            messages=conv,
            inferenceConfig={"maxTokens": max_tokens, "temperature": temperature},
        )
        text = resp["output"]["message"]["content"][0]["text"]
        u = resp.get("usage", {})
        return text, int(u.get("inputTokens", 0)), int(u.get("outputTokens", 0))


# ---- deterministic mock so the mesh runs with zero AWS ----------------------
def _mock_complete(system: str, messages: list[dict], model_id: str) -> tuple[str, int, int]:
    """Heuristic stand-in for an LLM. Keys off intent hints in the system prompt
    so Front Desk routing and specialist replies are reproducible in tests."""
    last = messages[-1]["text"] if messages else ""
    lo = last.lower()
    s_lo = system.lower()

    if "grade" in s_lo or "judge" in s_lo:
        # deterministic stand-in judge: a substantive reply with no failure markers
        # counts as resolving the issue. Real Bedrock does real grading.
        bad = any(w in lo for w in ("couldn't", "could not", "didn't respond",
                                    "unavailable", "proceed without", "no reply"))
        out = json.dumps({"pass": len(last) > 20 and not bad})
    elif "classify" in s_lo or "route" in s_lo:
        out = json.dumps({"departments": _mock_route(lo, system)})
    elif "synthesi" in s_lo or "merge" in s_lo or "final reply" in s_lo:
        out = ("Thanks for reaching out — here's what I found:\n" + last)
    else:
        out = f"[mock:{('sonnet' if 'sonnet' in model_id else 'haiku')}] {last[:240]}"

    in_tok = (len(system) + len(last)) // 4
    out_tok = len(out) // 4
    return out, in_tok, out_tok


def _mock_route(message_lo: str, system: str) -> list[str]:
    """Deterministic stand-in for LLM routing.

    Reads the capability catalog embedded in the system prompt (the first {...}
    block — it has no nested braces) and selects departments whose tags appear in
    the message. This keeps routing genuinely card-driven: a new department with
    new tags is routable with no code change. Falls back to a small keyword
    heuristic when no catalog is supplied (e.g. direct unit-test calls).
    """
    m = re.search(r"\{[^{}]*\}", system)
    catalog = {}
    if m:
        try:
            catalog = json.loads(m.group(0))
        except Exception:
            catalog = {}

    if catalog:
        depts: list[str] = []
        for name, tags in catalog.items():
            if not isinstance(tags, list):
                continue
            if any(len(str(t)) >= 3 and (str(t).lower() in message_lo
                                         or str(t).lower().rstrip("s") in message_lo)
                   for t in tags):
                depts.append(name)
        return depts

    depts = []
    if any(w in message_lo for w in ("charge", "charged", "refund", "bill", "payment", "money")):
        depts.append("billing")
    if any(w in message_lo for w in ("ship", "order", "deliver", "track", "package", "arrive")):
        depts.append("order")
    if any(w in message_lo for w in ("policy", "return", "warranty", "how do i", "how to")):
        depts.append("knowledge")
    return depts
