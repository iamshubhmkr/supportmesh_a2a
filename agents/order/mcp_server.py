"""Logistics department's MCP server: the only way to touch order data.
Includes an injectable failure flag for the Phase-5 resilience demo."""
from __future__ import annotations

import os
import sqlite3

from mcp.server.fastmcp import FastMCP
from shared.config import get_settings

mcp = FastMCP("order-tools")


def _con() -> sqlite3.Connection:
    con = sqlite3.connect(get_settings().db_path)
    con.row_factory = sqlite3.Row
    return con


def track_order_impl(order_id: str) -> dict:
    # ORDER_TOOL_FAIL=1 simulates a flaky carrier API for resilience testing.
    if os.getenv("ORDER_TOOL_FAIL") == "1":
        raise RuntimeError("carrier API timeout (injected)")
    con = _con()
    row = con.execute(
        "SELECT order_id, item, status, carrier, tracking, eta FROM orders WHERE order_id = ?",
        (order_id,),
    ).fetchone()
    con.close()
    return dict(row) if row else {"error": "order_not_found", "order_id": order_id}


@mcp.tool()
def track_order(order_id: str) -> dict:
    """Get shipment status, carrier, tracking and ETA for an order."""
    return track_order_impl(order_id)


if __name__ == "__main__":
    mcp.run()
