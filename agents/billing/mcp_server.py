"""Billing department's MCP server: the ONLY way to touch the payments data.

Tools are registered with FastMCP (real MCP server for Docker via `mcp.run()`)
and also exposed as plain callables so the agent can use them in-process during
tests/dev (mcp_mode=inproc). Same logic, two transports.

INTERVIEW NOTE: this is the vertical axis — agent -> its own tools. Finance owns
this server; no other agent can reach the payments table except by asking the
Billing Agent over A2A.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

from mcp.server.fastmcp import FastMCP

from shared.config import get_settings

mcp = FastMCP("billing-tools")


def _con() -> sqlite3.Connection:
    con = sqlite3.connect(get_settings().db_path)
    con.row_factory = sqlite3.Row
    return con


# ---- plain implementations (used in-process) --------------------------------
def find_charges_impl(order_id: str) -> list[dict]:
    con = _con()
    rows = con.execute(
        "SELECT charge_id, amount_inr, card_last4, status, created_at "
        "FROM payments WHERE order_id = ? ORDER BY created_at", (order_id,)
    ).fetchall()
    con.close()
    return [dict(r) for r in rows]


def issue_refund_impl(charge_id: str, idempotency_key: str) -> dict:
    """Refund a charge. Idempotent: a charge already refunded returns the same
    result instead of refunding twice."""
    con = _con()
    row = con.execute("SELECT status FROM payments WHERE charge_id = ?", (charge_id,)).fetchone()
    if row is None:
        con.close()
        return {"ok": False, "error": "charge_not_found", "charge_id": charge_id}
    if row["status"] == "refunded":
        con.close()
        return {"ok": True, "charge_id": charge_id, "already_refunded": True,
                "idempotency_key": idempotency_key}
    con.execute("UPDATE payments SET status = 'refunded' WHERE charge_id = ?", (charge_id,))
    con.commit()
    con.close()
    return {"ok": True, "charge_id": charge_id, "refunded_at": datetime.now(timezone.utc).isoformat(),
            "idempotency_key": idempotency_key}


# ---- MCP tool registrations -------------------------------------------------
@mcp.tool()
def find_charges(order_id: str) -> list[dict]:
    """List all payment charges for an order id."""
    return find_charges_impl(order_id)


@mcp.tool()
def issue_refund(charge_id: str, idempotency_key: str) -> dict:
    """Refund a charge by id. Requires an idempotency key so retries are safe."""
    return issue_refund_impl(charge_id, idempotency_key)


if __name__ == "__main__":
    # Real MCP server over stdio (used inside the billing container).
    mcp.run()
