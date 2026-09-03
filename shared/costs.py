"""Per-agent token + cost accounting, persisted to Redis when available.

Falls back to an in-process dict so unit tests and offline runs work with no Redis.
Pricing is approximate USD per 1M tokens; adjust to current Bedrock rates.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass

# Approximate Bedrock prices (USD per 1M tokens). Update as rates change.
PRICES = {
    "haiku": {"in": 0.80, "out": 4.00},
    "sonnet": {"in": 3.00, "out": 15.00},
    "titan-embed": {"in": 0.02, "out": 0.0},   # Titan Text Embeddings v2
    "mock": {"in": 0.0, "out": 0.0},
}


# Bedrock prompt caching: cache reads bill at 10% of the input price, cache
# writes at 125% (Anthropic models). Approximate; update with the rate card.
CACHE_READ_FACTOR = 0.10
CACHE_WRITE_FACTOR = 1.25


def price_for(model_id: str, in_tokens: int, out_tokens: int,
              cache_read_tokens: int = 0, cache_write_tokens: int = 0) -> float:
    key = "mock"
    if "haiku" in model_id:
        key = "haiku"
    elif "sonnet" in model_id:
        key = "sonnet"
    elif "titan" in model_id or "embed" in model_id:
        key = "titan-embed"
    p = PRICES[key]
    return ((in_tokens / 1_000_000) * p["in"] + (out_tokens / 1_000_000) * p["out"]
            + (cache_read_tokens / 1_000_000) * p["in"] * CACHE_READ_FACTOR
            + (cache_write_tokens / 1_000_000) * p["in"] * CACHE_WRITE_FACTOR)


@dataclass
class Usage:
    calls: int = 0
    in_tokens: int = 0
    out_tokens: int = 0
    cache_read_tokens: int = 0   # prompt-cache hits (billed at a fraction)
    usd: float = 0.0


GLOBAL_SESSION = "__global__"


class CostTracker:
    """Thread-safe cost tracker. Uses Redis if a client is given, else memory.

    Two kinds of counters:
      * per-agent lifetime totals -> the `make costs` report.
      * per-session spend (key scoped by a session id, with a TTL) -> what the
        budget breaker reads. The TTL makes it a rolling window so it can never
        accumulate forever and permanently trip the breaker; reset_session clears it.
    """

    def __init__(self, redis_client=None, namespace: str = "costs",
                 ttl_seconds: int = 3600):
        self._redis = redis_client
        self._ns = namespace
        self._ttl = ttl_seconds
        self._lock = threading.Lock()
        self._mem: dict[str, Usage] = {}
        self._sessions: dict[str, float] = {}

    def _skey(self, session: str) -> str:
        return f"{self._ns}:session:{session}"

    def record(self, agent: str, model_id: str, in_tokens: int, out_tokens: int,
               session: str = GLOBAL_SESSION, cache_read_tokens: int = 0,
               cache_write_tokens: int = 0) -> float:
        usd = price_for(model_id, in_tokens, out_tokens, cache_read_tokens, cache_write_tokens)
        if self._redis is not None:
            pipe = self._redis.pipeline()
            base = f"{self._ns}:{agent}"
            pipe.hincrby(base, "calls", 1)
            pipe.hincrby(base, "in_tokens", in_tokens)
            pipe.hincrby(base, "out_tokens", out_tokens)
            pipe.hincrby(base, "cache_read_tokens", cache_read_tokens)
            pipe.hincrbyfloat(base, "usd", usd)
            pipe.hincrbyfloat(self._skey(session), "usd", usd)
            pipe.expire(self._skey(session), self._ttl)  # rolling window
            pipe.execute()
        else:
            with self._lock:
                u = self._mem.setdefault(agent, Usage())
                u.calls += 1
                u.in_tokens += in_tokens
                u.out_tokens += out_tokens
                u.cache_read_tokens += cache_read_tokens
                u.usd += usd
                self._sessions[session] = self._sessions.get(session, 0.0) + usd
        return usd

    def session_usd(self, session: str = GLOBAL_SESSION) -> float:
        if self._redis is not None:
            v = self._redis.hget(self._skey(session), "usd")
            return float(v) if v else 0.0
        with self._lock:
            return self._sessions.get(session, 0.0)

    def reset_session(self, session: str = GLOBAL_SESSION) -> None:
        if self._redis is not None:
            self._redis.delete(self._skey(session))
        else:
            with self._lock:
                self._sessions.pop(session, None)

    def report(self) -> dict[str, Usage]:
        if self._redis is not None:
            out: dict[str, Usage] = {}
            for key in self._redis.scan_iter(f"{self._ns}:*"):
                name = key.split(":", 1)[1] if isinstance(key, str) else key.decode().split(":", 1)[1]
                if name.startswith("session:"):
                    continue  # session counters aren't agents
                h = self._redis.hgetall(key) or {}

                def g(k: str, h=h):
                    return h.get(k) or h.get(k.encode())
                out[name] = Usage(
                    calls=int(g("calls") or 0),
                    in_tokens=int(g("in_tokens") or 0),
                    out_tokens=int(g("out_tokens") or 0),
                    cache_read_tokens=int(g("cache_read_tokens") or 0),
                    usd=float(g("usd") or 0.0),
                )
            return out
        with self._lock:
            return dict(self._mem)
