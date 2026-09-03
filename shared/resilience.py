"""Small, dependency-free resilience primitives.

  * retry(): jittered exponential backoff — ONLY for idempotent operations.
  * CircuitBreaker: per-key breaker that stops hammering a peer that keeps failing,
    with a half-open trial after a cooldown.

Used by Order (retry a flaky carrier tool) and Front Desk (skip a down peer).
"""
from __future__ import annotations

import random
import time
from typing import Callable, TypeVar

T = TypeVar("T")


def retry(fn: Callable[[], T], attempts: int = 3, base_delay: float = 0.05,
          max_delay: float = 1.0, exceptions: tuple[type[BaseException], ...] = (Exception,)) -> T:
    """Call fn() up to `attempts` times with exponential backoff + jitter.

    WHY jitter: spreads retries so a recovering dependency isn't hit by a
    synchronized thundering herd. Use ONLY for idempotent calls (reads, or writes
    guarded by an idempotency key) — never for a bare refund.
    """
    last: BaseException | None = None
    for i in range(attempts):
        try:
            return fn()
        except exceptions as exc:
            last = exc
            if i == attempts - 1:
                break
            delay = min(max_delay, base_delay * (2 ** i)) * (0.5 + random.random())
            time.sleep(delay)
    assert last is not None
    raise last


async def aretry(fn, attempts: int = 3, base_delay: float = 0.05, max_delay: float = 1.0,
                 exceptions: tuple[type[BaseException], ...] = (Exception,)):
    """retry() for coroutines: `await fn()` with the same jittered backoff, sleeping
    on the loop instead of blocking a thread."""
    import asyncio
    last: BaseException | None = None
    for i in range(attempts):
        try:
            return await fn()
        except exceptions as exc:
            last = exc
            if i == attempts - 1:
                break
            await asyncio.sleep(min(max_delay, base_delay * (2 ** i)) * (0.5 + random.random()))
    assert last is not None
    raise last


class CircuitBreaker:
    """Per-key circuit breaker.

    Opens after `fail_threshold` consecutive failures and stays open for
    `reset_seconds`; after that it allows a single trial (half-open) — a success
    closes it, another failure re-opens it.
    """

    def __init__(self, fail_threshold: int = 3, reset_seconds: float = 30.0):
        self.fail_threshold = fail_threshold
        self.reset_seconds = reset_seconds
        self._fails: dict[str, int] = {}
        self._opened_at: dict[str, float] = {}

    def is_open(self, key: str) -> bool:
        if self._fails.get(key, 0) < self.fail_threshold:
            return False
        # open — but allow a half-open trial once the cooldown has elapsed
        return (time.monotonic() - self._opened_at.get(key, 0.0)) < self.reset_seconds

    def record_success(self, key: str) -> None:
        self._fails.pop(key, None)
        self._opened_at.pop(key, None)

    def record_failure(self, key: str) -> None:
        self._fails[key] = self._fails.get(key, 0) + 1
        if self._fails[key] >= self.fail_threshold:
            self._opened_at[key] = time.monotonic()

    def reset(self) -> None:
        self._fails.clear()
        self._opened_at.clear()
