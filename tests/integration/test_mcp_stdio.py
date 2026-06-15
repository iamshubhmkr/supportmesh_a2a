"""MCP over stdio: the specialist agents reach their private tools via the REAL
MCP protocol (subprocess server, initialize -> list_tools -> call_tool), not a
direct Python import. This is the 'MCP is vertical' axis actually spoken.

These tests spawn the FastMCP servers as subprocesses, so they're slower than the
inproc tests — hence integration-only.
"""
import os

import pytest

from shared import mcp_client

BILLING_MCP = "agents.billing.mcp_server"
ORDER_MCP = "agents.order.mcp_server"


def test_mcp_stdio_handshake_lists_tools():
    """The discovery handshake: the client connects and the server advertises its
    tool schema over the protocol."""
    tools = mcp_client.list_tools(BILLING_MCP)
    assert set(tools) == {"find_charges", "issue_refund"}


def test_mcp_stdio_call_tool_returns_data():
    """A real call_tool round trip returns the structured result."""
    charges = mcp_client.call_tool(BILLING_MCP, "find_charges", {"order_id": "4521"})
    assert isinstance(charges, list) and len(charges) == 2
    assert all(c["status"] == "captured" for c in charges)


@pytest.fixture
def stdio_mode():
    """Flip the whole agent to mcp_mode=stdio for the duration of a test."""
    from shared.config import get_settings

    prev = os.environ.get("MCP_MODE")
    os.environ["MCP_MODE"] = "stdio"
    get_settings.cache_clear()
    yield
    if prev is None:
        os.environ.pop("MCP_MODE", None)
    else:
        os.environ["MCP_MODE"] = prev
    get_settings.cache_clear()


@pytest.mark.asyncio
async def test_billing_resolves_over_mcp_stdio(stdio_mode):
    """Billing finds the duplicate charge via the MCP protocol and pauses for
    verification — proving the agent's tool access really went over stdio."""
    from agents.billing.agent import handle, _MEM

    _MEM.pop("mcp-ctx", None)
    res = await handle("I was charged twice for order #4521", "mcp-ctx")
    assert res.state == "input_required"
    assert "last 4 digits" in res.text.lower()


@pytest.mark.asyncio
async def test_order_resolves_over_mcp_stdio(stdio_mode):
    """Order tracks a shipment via the MCP protocol."""
    from agents.order.agent import handle

    res = await handle("where is my order #4533?", "mcp-ctx2")
    assert res.state == "completed"
    assert res.artifact and res.artifact["order"]["order_id"] == "4533"
