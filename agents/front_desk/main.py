"""Front Desk service. Exposes its own A2A card plus a /chat endpoint the UI uses."""
from fastapi import FastAPI
from pydantic import BaseModel

from shared.telemetry import init_tracing
from shared.a2a_common import make_app
from shared.config import get_settings
from agents.front_desk.card import card
from agents.front_desk.agent import handle, handle_customer

# In single-process mode, peers must self-register. In http mode each peer is its
# own container reached over A2A, so we must NOT import their code here.
if get_settings().a2a_mode == "inproc":
    import agents.billing.agent   # noqa: F401
    import agents.order.agent     # noqa: F401
    import agents.knowledge.agent  # noqa: F401

init_tracing("front-desk-agent")
app: FastAPI = make_app(card(), handle)


class ChatIn(BaseModel):
    text: str
    context_id: str = "demo"


@app.post("/chat")
async def chat(body: ChatIn):
    return await handle_customer(body.text, body.context_id)
