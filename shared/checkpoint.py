"""A LangGraph checkpointer that survives restarts using plain Redis.

WHY not langgraph-checkpoint-redis: that package needs Redis Stack modules
(RedisJSON/RediSearch); our compose runs stock redis:7-alpine. We keep
InMemorySaver's (battle-tested) semantics and mirror its state to Redis.

Layout: ONE KEY PER THREAD (`<key>:thread:<thread_id>`), each with a TTL.
v1 pickled the whole saver into one key on every write — O(all conversations)
per checkpoint and a blob that only ever grew. Now a write persists just the
thread it touched, an idle conversation expires with CONVERSATION_TTL_SECONDS,
and boot restores whatever threads are still alive.

INTERVIEW NOTE: this is what makes Billing's interrupt() pauses durable — kill
the Billing container mid-verification (or mid-approval) and the resumed turn
picks the graph up from Redis, so the A2A INPUT_REQUIRED round-trip survives.
"""
from __future__ import annotations

import pickle

import structlog
from langgraph.checkpoint.memory import InMemorySaver

logger = structlog.get_logger("checkpoint")


class RedisPickleSaver(InMemorySaver):
    def __init__(self, redis_client, key: str, ttl_seconds: int | None = None) -> None:
        super().__init__()
        self._redis = redis_client
        self._key = key
        if ttl_seconds is None:
            from shared.config import get_settings
            ttl_seconds = get_settings().conversation_ttl_seconds
        self._ttl = ttl_seconds
        self._load_all()

    # -- persistence ----------------------------------------------------------
    def _tkey(self, thread_id: str) -> str:
        return f"{self._key}:thread:{thread_id}"

    def _load_all(self) -> None:
        n = 0
        for raw_key in self._redis.scan_iter(f"{self._key}:thread:*"):
            raw = self._redis.get(raw_key)
            if not raw:
                continue
            try:
                data = pickle.loads(raw)
            except Exception as exc:  # noqa: BLE001 - a corrupt blob must not brick the agent
                logger.warning("checkpoint_load_failed", key=str(raw_key), error=str(exc))
                continue
            tid = data["thread_id"]
            # rebuild the defaultdict layers InMemorySaver expects (lambdas in the
            # factories are why we can't pickle the saver's attributes directly)
            for ns, checkpoints in data["storage"].items():
                self.storage[tid][ns] = checkpoints
            self.writes.update(data["writes"])
            self.blobs.update(data["blobs"])
            n += 1
        if n:
            logger.info("checkpoints_restored", key=self._key, threads=n)

    def _dump_thread(self, thread_id: str) -> None:
        if thread_id not in self.storage:
            self._redis.delete(self._tkey(thread_id))
            return
        # writes/blobs are keyed by tuples that start with the thread_id
        data = {
            "thread_id": thread_id,
            "storage": {ns: dict(cps) for ns, cps in self.storage[thread_id].items()},
            "writes": {k: v for k, v in self.writes.items() if k and k[0] == thread_id},
            "blobs": {k: v for k, v in self.blobs.items() if k and k[0] == thread_id},
        }
        self._redis.set(self._tkey(thread_id), pickle.dumps(data), ex=self._ttl)

    @staticmethod
    def _thread_of(config) -> str:
        return str(config["configurable"]["thread_id"])

    # -- every mutating op persists its thread --------------------------------
    def put(self, config, *args, **kwargs):
        result = super().put(config, *args, **kwargs)
        self._dump_thread(self._thread_of(config))
        return result

    def put_writes(self, config, *args, **kwargs):
        result = super().put_writes(config, *args, **kwargs)
        self._dump_thread(self._thread_of(config))
        return result

    def delete_thread(self, thread_id: str) -> None:
        super().delete_thread(thread_id)
        self._dump_thread(thread_id)

    # -- async graph path: persist off the event loop -------------------------
    # WHY: InMemorySaver's aput() just calls put() (no I/O). Ours writes to Redis,
    # which would block the loop for the round trip; do the in-memory part
    # inline and the Redis write in a thread.
    async def aput(self, config, *args, **kwargs):
        import asyncio
        result = InMemorySaver.put(self, config, *args, **kwargs)
        await asyncio.to_thread(self._dump_thread, self._thread_of(config))
        return result

    async def aput_writes(self, config, *args, **kwargs):
        import asyncio
        result = InMemorySaver.put_writes(self, config, *args, **kwargs)
        await asyncio.to_thread(self._dump_thread, self._thread_of(config))
        return result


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
