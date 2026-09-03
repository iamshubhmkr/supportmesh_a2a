"""Front Desk service. Exposes its own A2A card plus the /chat endpoints the UI uses:
POST /chat (one blocking reply) and POST /chat/stream (SSE: live delegation lifecycle
events as they happen, then the final reply)."""
import asyncio
import json

from fastapi import FastAPI
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from shared.telemetry import init_tracing
from shared.a2a_common import make_app
from shared.config import get_settings
from agents.front_desk.card import card
from agents.front_desk.agent import (
    handle, handle_customer, subscribe_events, unsubscribe_events,
)

# In single-process mode, peers must self-register. In http mode each peer is its
# own container reached over A2A, so we must NOT import their code here.
if get_settings().a2a_mode == "inproc":
    import agents.billing.agent   # noqa: F401
    import agents.order.agent     # noqa: F401
    import agents.knowledge.agent  # noqa: F401

init_tracing("front-desk-agent")


async def _ready() -> dict:
    # Front Desk can only work if it has discovered at least one peer's card
    from agents.front_desk.discovery import peer_index
    return {"peers_discovered": bool(peer_index(refresh=True))}


app: FastAPI = make_app(card(), handle, ready_check=_ready, department="front_desk")


class ChatIn(BaseModel):
    text: str
    context_id: str = "demo"


@app.post("/chat")
async def chat(body: ChatIn):
    return await handle_customer(body.text, body.context_id)


@app.post("/chat/stream")
async def chat_stream(body: ChatIn):
    """Server-Sent Events: `task_update` per delegation lifecycle event (in http
    mode these are the peer's real A2A stream events), then one `done` with the
    full reply. This is what makes the UI task board live instead of post-hoc."""
    queue: asyncio.Queue = asyncio.Queue()
    subscribe_events(body.context_id, queue.put_nowait)

    async def gen():
        task = asyncio.create_task(handle_customer(body.text, body.context_id))
        try:
            while not task.done() or not queue.empty():
                try:
                    ev = await asyncio.wait_for(queue.get(), timeout=0.25)
                except TimeoutError:
                    continue
                yield f"event: task_update\ndata: {json.dumps(ev)}\n\n"
            try:
                result = await task
            except Exception:  # noqa: BLE001 - same no-stack-trace rule as the A2A boundary
                result = {"reply": "Front Desk hit an internal error; please retry.",
                          "error": True}
            yield f"event: done\ndata: {json.dumps(result)}\n\n"
        finally:
            unsubscribe_events(body.context_id)

    return StreamingResponse(gen(), media_type="text/event-stream")
