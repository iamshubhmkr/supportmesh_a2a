"""Billing department's MCP server: the ONLY way to touch the payments data.

Runs three ways (same tools, same schemas):
  * imported in-process (mcp_mode=inproc: the agent calls the FastMCP registry),
  * `python -m agents.billing.mcp_server` over stdio (mcp_mode=stdio),
  * MCP_TRANSPORT=streamable-http as its own container (mcp_mode=http) — then this
    process holds the only mount of the payments DB and the agent container has
    no path to it except these two tools.

INTERVIEW NOTE: this is the vertical axis — agent -> its own tools. Finance owns
this server; no other agent can reach the payments table except by asking the
Billing Agent over A2A. The tool ANNOTATIONS are part of the contract: the agent
reads readOnlyHint/idempotentHint to decide what is safe to retry.
"""
from __future__ import annotations

import os
import sqlite3
from datetime import datetime, UTC

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from shared.config import get_settings

mcp = FastMCP("billing-tools",
              host=os.getenv("MCP_HOST", "0.0.0.0"),
              port=int(os.getenv("MCP_PORT", "9002")))


def _con() -> sqlite3.Connection:
    con = sqlite3.connect(get_settings().db_path)
    con.row_factory = sqlite3.Row
    return con


# ---- plain implementations ----------------------------------------------------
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
    return {"ok": True, "charge_id": charge_id, "refunded_at": datetime.now(UTC).isoformat(),
            "idempotency_key": idempotency_key}


# ---- MCP tool registrations ---------------------------------------------------
@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
def find_charges(order_id: str) -> list[dict]:
    """List all payment charges for an order id (charge_id, amount_inr, card_last4,
    status = captured|refunded, created_at). Two captured charges with the same
    amount on one order indicate a duplicate billing."""
    return find_charges_impl(order_id)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True,
                                      idempotentHint=True))
def issue_refund(charge_id: str, idempotency_key: str) -> dict:
    """Refund a captured charge by charge_id. Requires an idempotency key so a
    retried request cannot refund twice. Only call for a verified duplicate."""
    return issue_refund_impl(charge_id, idempotency_key)


if __name__ == "__main__":
    # stdio (default) for a subprocess; streamable-http to run as a service.
    mcp.run(transport=os.getenv("MCP_TRANSPORT", "stdio"))  # type: ignore[arg-type]
