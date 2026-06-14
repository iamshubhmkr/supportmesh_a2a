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
    "mock": {"in": 0.0, "out": 0.0},
}


def price_for(model_id: str, in_tokens: int, out_tokens: int) -> float:
    key = "mock"
    if "haiku" in model_id:
        key = "haiku"
    elif "sonnet" in model_id:
        key = "sonnet"
    p = PRICES[key]
    return (in_tokens / 1_000_000) * p["in"] + (out_tokens / 1_000_000) * p["out"]


@dataclass
class Usage:
    calls: int = 0
    in_tokens: int = 0
    out_tokens: int = 0
    usd: float = 0.0


class CostTracker:
    """Thread-safe cost tracker. Uses Redis if a client is given, else memory."""

    def __init__(self, redis_client=None, namespace: str = "costs"):
        self._redis = redis_client
        self._ns = namespace
        self._lock = threading.Lock()
        self._mem: dict[str, Usage] = {}

    def record(self, agent: str, model_id: str, in_tokens: int, out_tokens: int) -> float:
        usd = price_for(model_id, in_tokens, out_tokens)
        if self._redis is not None:
            pipe = self._redis.pipeline()
            base = f"{self._ns}:{agent}"
            pipe.hincrby(base, "calls", 1)
            pipe.hincrby(base, "in_tokens", in_tokens)
            pipe.hincrby(base, "out_tokens", out_tokens)
            pipe.hincrbyfloat(base, "usd", usd)
            pipe.hincrbyfloat(f"{self._ns}:__session__", "usd", usd)
            pipe.execute()
        else:
            with self._lock:
                u = self._mem.setdefault(agent, Usage())
                u.calls += 1
                u.in_tokens += in_tokens
                u.out_tokens += out_tokens
                u.usd += usd
                s = self._mem.setdefault("__session__", Usage())
                s.usd += usd
        return usd

    def session_usd(self) -> float:
        if self._redis is not None:
            v = self._redis.hget(f"{self._ns}:__session__", "usd")
            return float(v) if v else 0.0
        with self._lock:
            return self._mem.get("__session__", Usage()).usd

    def report(self) -> dict[str, Usage]:
        if self._redis is not None:
            out: dict[str, Usage] = {}
            for key in self._redis.scan_iter(f"{self._ns}:*"):
                name = key.split(":", 1)[1] if isinstance(key, str) else key.decode().split(":", 1)[1]
                h = self._redis.hgetall(key)
                g = (lambda k: h.get(k) or h.get(k.encode()) if h else None)
                out[name] = Usage(
                    calls=int(g("calls") or 0),
                    in_tokens=int(g("in_tokens") or 0),
                    out_tokens=int(g("out_tokens") or 0),
                    usd=float(g("usd") or 0.0),
                )
            return out
        with self._lock:
            return dict(self._mem)
