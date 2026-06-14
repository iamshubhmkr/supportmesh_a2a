"""Pydantic models for OUR payloads (distinct from A2A protocol proto types)."""
from __future__ import annotations

from pydantic import BaseModel


class DelegationResult(BaseModel):
    """What Front Desk gets back from one specialist task."""
    agent: str
    state: str               # completed | input_required | failed | rejected
    text: str = ""           # human-readable summary / question
    artifact: dict | None = None


class CustomerTurn(BaseModel):
    text: str
    context_id: str | None = None
