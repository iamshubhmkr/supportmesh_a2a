"""Billing service: A2A card + RPC, plus the Finance OPERATOR console endpoints.

The approval endpoints are NOT part of A2A — they are Finance's own internal
surface (a human in Finance resumes a paused refund). The customer-facing side of
the same pause is the A2A INPUT_REQUIRED that Front Desk relays.
"""
from fastapi import HTTPException
from pydantic import BaseModel

from shared.telemetry import init_tracing
from shared.a2a_common import make_app
from agents.billing.card import card
from agents.billing.agent import handle, pending_approvals, resolve_approval

init_tracing("billing-agent")
app = make_app(card(), handle, department="billing")


class Decision(BaseModel):
    approved: bool
    by: str = "operator"
    note: str = ""


@app.get("/approvals")
async def list_approvals():
    """Refunds paused for a Finance operator's decision."""
    return {"pending": pending_approvals()}


@app.post("/approvals/{context_id}")
async def decide(context_id: str, body: Decision):
    try:
        res = await resolve_approval(context_id, body.approved, by=body.by, note=body.note)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return res.model_dump()
