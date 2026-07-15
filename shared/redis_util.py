"""One place that turns REDIS_URL into a client-or-None.

Every optional-Redis feature (task store, LLM cache/cost counters, Front Desk
memory, Billing checkpointer) follows the same rule: try once, degrade to the
in-memory fallback if Redis is unreachable — the mesh never hard-depends on infra.
"""
from __future__ import annotations

import structlog

logger = structlog.get_logger("redis")


def redis_or_none(url: str, timeout: float = 1.0, feature: str = ""):
    """A pinged redis client, or None if the connection fails (logged, not raised)."""
    try:
        import redis

        client = redis.from_url(url, socket_connect_timeout=timeout)
        client.ping()
        return client
    except Exception as exc:  # noqa: BLE001 - degrade to memory, never crash
        logger.warning("redis_unavailable", feature=feature, error=str(exc))
        return None
