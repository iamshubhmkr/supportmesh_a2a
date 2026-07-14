"""Pydantic models for OUR payloads (distinct from A2A protocol proto types)."""
from __future__ import annotations

from pydantic import BaseModel, Field


class DelegationResult(BaseModel):
    """What Front Desk gets back from one specialist task."""
    agent: str
    state: str               # completed | input_required | failed | rejected | canceled | auth_required
    text: str = ""           # human-readable summary / question
    artifact: dict | None = None
    # ordered A2A lifecycle states observed over the wire (e.g. submitted, working,
    # completed) — empty in inproc mode, populated when streaming over HTTP.
    events: list[str] = Field(default_factory=list)


class CustomerTurn(BaseModel):
    text: str
    context_id: str | None = None
