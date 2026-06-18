"""Per-department A2A auth: when AUTH_SECRET is set, the RPC endpoint requires a
valid signed JWT; the client attaches one automatically."""
import os
import socket
import threading
import time

import httpx
import pytest

SECRET = "test-shared-secret-at-least-32-bytes-long!!"


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _serve(app, port: int) -> None:
    import uvicorn

    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None
    server.run()


def _wait_health(port: int, timeout: float = 20.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if httpx.get(f"http://127.0.0.1:{port}/health", timeout=1).status_code == 200:
                return True
        except Exception:
            pass
        time.sleep(0.2)
    return False


@pytest.fixture
def auth_knowledge(seeded_db):
    from shared.config import get_settings

    keys = ("A2A_MODE", "LLM_PROVIDER", "AUTH_SECRET", "KNOWLEDGE_URL")
    saved = {k: os.environ.get(k) for k in keys}
    port = _free_port()
    os.environ.update(A2A_MODE="http", LLM_PROVIDER="mock", AUTH_SECRET=SECRET,
                      KNOWLEDGE_URL=f"http://127.0.0.1:{port}")
    get_settings.cache_clear()

    from shared.a2a_common import make_app
    from agents.knowledge.card import card
    from agents.knowledge.agent import handle

    threading.Thread(target=_serve, args=(make_app(card(), handle), port), daemon=True).start()
    assert _wait_health(port)
    yield port

    for k, v in saved.items():
        os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
    get_settings.cache_clear()


@pytest.mark.asyncio
async def test_rpc_without_token_is_rejected(auth_knowledge):
    port = auth_knowledge
    r = httpx.post(f"http://127.0.0.1:{port}/",
                   json={"jsonrpc": "2.0", "method": "message/send", "id": 1}, timeout=5)
    assert r.status_code == 401


@pytest.mark.asyncio
async def test_health_and_card_stay_open(auth_knowledge):
    port = auth_knowledge
    assert httpx.get(f"http://127.0.0.1:{port}/health", timeout=5).status_code == 200
    card = httpx.get(f"http://127.0.0.1:{port}/.well-known/agent-card.json", timeout=5)
    assert card.status_code == 200  # discovery is public


@pytest.mark.asyncio
async def test_authenticated_call_succeeds(auth_knowledge):
    from shared.a2a_common import call_peer_http
    from shared.config import get_settings

    # call_peer_http attaches a JWT because AUTH_SECRET is set
    res = await call_peer_http(get_settings().knowledge_url, "what is your return policy?", "auth-ctx")
    assert res.state == "completed"
