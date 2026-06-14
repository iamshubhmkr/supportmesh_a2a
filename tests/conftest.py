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


@pytest.fixture(autouse=True)
def reset_agent_memory():
    """Each test starts with clean per-agent conversation memory."""
    yield
    try:
        from agents.billing.agent import _MEM as bmem
        bmem.clear()
    except Exception:
        pass
    try:
        from agents.front_desk.agent import _MEM as fmem
        fmem.clear()
    except Exception:
        pass
