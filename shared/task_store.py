"""Redis-backed A2A TaskStore so tasks survive an agent restart.

The SDK ships InMemoryTaskStore (lost on restart) and a SQLAlchemy
DatabaseTaskStore; this is a small Redis store matching the same async
save/get/list/delete interface. Tasks are stored as serialized protobuf under a
per-agent namespace.

NOTE: uses the synchronous redis client (consistent with CostTracker); the ops are
local and sub-millisecond. A redis.asyncio variant is the obvious upgrade.
"""
from __future__ import annotations

from a2a.server.tasks.task_store import TaskStore
from a2a.types import ListTasksResponse, Task


class RedisTaskStore(TaskStore):
    def __init__(self, redis_client, namespace: str = "a2a:tasks"):
        self._redis = redis_client
        self._ns = namespace

    def _key(self, task_id: str) -> str:
        return f"{self._ns}:{task_id}"

    async def save(self, task: Task, context=None) -> None:
        self._redis.set(self._key(task.id), task.SerializeToString())

    async def get(self, task_id: str, context=None) -> Task | None:
        data = self._redis.get(self._key(task_id))
        return Task.FromString(data) if data else None

    async def delete(self, task_id: str, context=None) -> None:
        self._redis.delete(self._key(task_id))

    async def list(self, params=None, context=None) -> ListTasksResponse:
        tasks = []
        for key in self._redis.scan_iter(f"{self._ns}:*"):
            data = self._redis.get(key)
            if data:
                tasks.append(Task.FromString(data))
        return ListTasksResponse(tasks=tasks)
