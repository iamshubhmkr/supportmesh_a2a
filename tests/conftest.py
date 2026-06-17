import os
import sqlite3
from pathlib import Path

import pytest

# Force the whole mesh into offline/deterministic mode for tests.
os.environ.setdefault("LLM_PROVIDER", "mock")
os.environ.setdefault("A2A_MODE", "inproc")
os.environ.setdefault("MCP_MODE", "inproc")


@pytest.fixture(scope="session", autouse=True)
def seeded_db(tmp_path_factory):
    """Seed a throwaway SQLite DB and point config at it."""
    db = tmp_path_factory.mktemp("data") / "test.db"
    os.environ["DB_PATH"] = str(db)
    # config is lru_cached; clear so it picks up DB_PATH
    from shared.config import get_settings
    get_settings.cache_clear()
    sql = Path("data/seed.sql").read_text()
    con = sqlite3.connect(db)
    con.executescript(sql)
    con.commit()
    con.close()
    yield db


def pytest_collection_modifyitems(config, items):
    """Auto-apply the unit/integration markers by directory.

    WHY: the Makefile filters with `-m unit` / `-m integration`, but no test was
    ever decorated, so those targets selected ZERO tests. Mark by path instead of
    decorating every function.
    """
    for item in items:
        path = str(item.fspath).replace("\\", "/")
        if "/tests/unit/" in path:
            item.add_marker("unit")
        elif "/tests/integration/" in path:
            item.add_marker("integration")


@pytest.fixture(autouse=True)
def fresh_business_data(seeded_db):
    """Reset the seeded SQLite before EVERY test.

    WHY: refunds mutate the payments table (a duplicate charge becomes 'refunded'),
    so a test that refunds would otherwise hide the duplicate from a later test —
    making the suite order-dependent. Reseeding is sub-millisecond for this corpus.
    """
    from shared.config import get_settings
    sql = Path("data/seed.sql").read_text()
    con = sqlite3.connect(get_settings().db_path)
    con.executescript(sql)
    con.commit()
    con.close()
    yield


@pytest.fixture(autouse=True)
def reset_agent_memory():
    """Each test starts with clean per-agent conversation memory.

    Front Desk keeps a plain per-context dict; Billing keeps its state in a
    LangGraph checkpointer (keyed by context_id) — reset both.
    """
    yield
    try:
        from agents.billing.agent import reset_state
        reset_state()
    except Exception:
        pass
    try:
        from agents.front_desk.agent import _MEM as fmem, _BREAKER
        fmem.clear()
        _BREAKER.reset()
    except Exception:
        pass
