"""The /chat/stream SSE endpoint: lifecycle events arrive BEFORE the final reply,
so the UI task board is live rather than post-hoc."""
from __future__ import annotations

import json

import httpx
import pytest

from agents.front_desk.main import app  # noqa: F401 - also registers inproc peers


async def _stream_turn(client: httpx.AsyncClient, text: str, ctx: str):
    events: list[dict] = []
    done: dict | None = None
    async with client.stream("POST", "/chat/stream",
                             json={"text": text, "context_id": ctx}) as r:
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/event-stream")
        current = None
        async for line in r.aiter_lines():
            if line.startswith("event: "):
                current = line[len("event: "):].strip()
            elif line.startswith("data: "):
                data = json.loads(line[len("data: "):])
                if current == "done":
                    done = data
                else:
                    events.append(data)
    return events, done


@pytest.mark.asyncio
async def test_chat_stream_emits_lifecycle_then_reply():
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://fd") as client:
        events, done = await _stream_turn(
            client, "Where is my order #4521?", "sse-order")

    assert done is not None and done["reply"]
    order_states = [e["state"] for e in events if e.get("agent") == "order"]
    assert "delegated" in order_states           # emitted while the task ran
    assert order_states[-1] == "completed"       # terminal state observed live


@pytest.mark.asyncio
async def test_chat_stream_multi_department_pause():
    """Flagship over SSE: both delegations stream, and `done` carries the pause."""
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://fd") as client:
        events, done = await _stream_turn(
            client, "I was charged twice for order #4521 and it still hasn't shipped.",
            "sse-flagship")

    agents_seen = {e.get("agent") for e in events}
    assert {"billing", "order"} <= agents_seen   # parallel fan-out visible live
    assert done is not None and done["waiting_on"] == "billing"
