#!/bin/sh
# Seed this agent's local SQLite if (and only if) the tables are missing.
# WHY: the .db is gitignored and never built into the image, so without this
# Billing/Order hit "no such table" on the very first query. Idempotent: an
# already-populated DB (e.g. on a persisted volume) is left untouched.
set -e

python - <<'PY'
import os, sqlite3
from shared.config import get_settings

db = get_settings().db_path
ok = False
if os.path.exists(db):
    try:
        con = sqlite3.connect(db)
        con.execute("SELECT 1 FROM orders LIMIT 1")
        con.execute("SELECT 1 FROM payments LIMIT 1")
        con.close()
        ok = True
    except Exception:
        ok = False

if ok:
    print("[entrypoint] business DB present; skipping seed")
else:
    from data.seed_db import main as seed
    seed()
PY

exec "$@"
