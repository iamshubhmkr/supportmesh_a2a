import pytest
from agents.knowledge.agent import handle as kn_handle


@pytest.mark.asyncio
async def test_returns_policy_with_sources():
    res = await kn_handle("what is your return window?", "ctx1")
    assert res.state == "completed"
    assert res.artifact and res.artifact["sources"]
    # the returns doc should be among the retrieved sources
    assert any("return" in s for s in res.artifact["sources"])
