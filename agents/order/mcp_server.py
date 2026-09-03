"""Logistics department's MCP server: the only way to touch order data.
Includes an injectable failure flag for the resilience demo. Runs in-process,
over stdio, or as its own Streamable-HTTP service (see billing/mcp_server.py)."""
from __future__ import annotations

import os
import sqlite3

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from shared.config import get_settings

mcp = FastMCP("order-tools",
              host=os.getenv("MCP_HOST", "0.0.0.0"),
              port=int(os.getenv("MCP_PORT", "9003")))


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


# readOnlyHint tells the agent this lookup is safe to retry on a carrier blip.
@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
def track_order(order_id: str) -> dict:
    """Get shipment status (placed|packed|shipped|delivered), carrier, tracking
    number and ETA for an order id."""
    return track_order_impl(order_id)


if __name__ == "__main__":
    mcp.run(transport=os.getenv("MCP_TRANSPORT", "stdio"))  # type: ignore[arg-type]
