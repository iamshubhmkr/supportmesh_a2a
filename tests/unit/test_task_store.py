"""Redis-backed A2A task store — tasks survive a process restart.

Uses fakeredis (pure-Python, no server) so this stays a zero-infra unit test.
"""
import fakeredis
import pytest

from a2a.helpers.proto_helpers import new_task
from a2a.types import TaskState

from shared.task_store import RedisTaskStore


@pytest.mark.asyncio
async def test_save_get_delete_roundtrip():
    store = RedisTaskStore(fakeredis.FakeStrictRedis())
    await store.save(new_task("t-1", "ctx-1", TaskState.TASK_STATE_WORKING))

    got = await store.get("t-1")
    assert got is not None and got.id == "t-1" and got.context_id == "ctx-1"

    await store.delete("t-1")
    assert await store.get("t-1") is None


@pytest.mark.asyncio
async def test_task_survives_restart():
    server = fakeredis.FakeServer()  # the backing store
    await RedisTaskStore(fakeredis.FakeStrictRedis(server=server)).save(
        new_task("t-9", "ctx-9", TaskState.TASK_STATE_COMPLETED))

    # simulate a restart: a brand-new client + store against the same backing store
    got = await RedisTaskStore(fakeredis.FakeStrictRedis(server=server)).get("t-9")
    assert got is not None and got.id == "t-9"


@pytest.mark.asyncio
async def test_list_returns_saved_tasks():
    store = RedisTaskStore(fakeredis.FakeStrictRedis())
    await store.save(new_task("a", "c", TaskState.TASK_STATE_WORKING))
    await store.save(new_task("b", "c", TaskState.TASK_STATE_WORKING))
    resp = await store.list()
    assert {t.id for t in resp.tasks} == {"a", "b"}
