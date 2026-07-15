"""A LangGraph checkpointer that survives restarts using plain Redis.

WHY not langgraph-checkpoint-redis: that package needs Redis Stack modules
(RedisJSON/RediSearch); our compose runs stock redis:7-alpine. For this corpus
the simplest correct thing is to keep InMemorySaver's (battle-tested) semantics
and mirror its state to one Redis key after every write, restoring it on boot.
Whole-state persistence is O(all threads) per write — fine at demo scale; a real
per-thread schema is the production upgrade.

INTERVIEW NOTE: this is what makes Billing's interrupt() pause durable — kill the
Billing container mid-verification and the resumed turn picks the graph up from
Redis, so the A2A INPUT_REQUIRED round-trip survives a restart.
"""
from __future__ import annotations

import pickle

import structlog
from langgraph.checkpoint.memory import InMemorySaver

logger = structlog.get_logger("checkpoint")


class RedisPickleSaver(InMemorySaver):
    def __init__(self, redis_client, key: str) -> None:
        super().__init__()
        self._redis = redis_client
        self._key = key
        self._load()

    # -- persistence ----------------------------------------------------------
    def _load(self) -> None:
        raw = self._redis.get(self._key)
        if not raw:
            return
        try:
            data = pickle.loads(raw)
        except Exception as exc:  # noqa: BLE001 - a corrupt blob must not brick the agent
            logger.warning("checkpoint_load_failed", key=self._key, error=str(exc))
            return
        # rebuild the defaultdict layers InMemorySaver expects (lambdas in the
        # factories are why we can't pickle the saver's attributes directly)
        for tid, ns_map in data["storage"].items():
            for ns, checkpoints in ns_map.items():
                self.storage[tid][ns] = checkpoints
        self.writes.update(data["writes"])
        self.blobs.update(data["blobs"])

    def _dump(self) -> None:
        data = {
            "storage": {t: {ns: dict(cps) for ns, cps in m.items()}
                        for t, m in self.storage.items()},
            "writes": dict(self.writes),
            "blobs": dict(self.blobs),
        }
        self._redis.set(self._key, pickle.dumps(data))

    # -- every mutating op persists -------------------------------------------
    def put(self, *args, **kwargs):
        result = super().put(*args, **kwargs)
        self._dump()
        return result

    def put_writes(self, *args, **kwargs):
        result = super().put_writes(*args, **kwargs)
        self._dump()
        return result

    def delete_thread(self, thread_id: str) -> None:
        super().delete_thread(thread_id)
        self._dump()


def durable_checkpointer(key: str):
    """A RedisPickleSaver when TASK_STORE_BACKEND=redis and Redis is reachable,
    else a plain InMemorySaver (tests/dev: resumable within the process only)."""
    from shared.config import get_settings
    from shared.redis_util import redis_or_none

    s = get_settings()
    if s.task_store_backend == "redis":
        client = redis_or_none(s.redis_url, feature="checkpointer")
        if client is not None:
            logger.info("checkpointer", backend="redis", key=key)
            return RedisPickleSaver(client, key)
    return InMemorySaver()
