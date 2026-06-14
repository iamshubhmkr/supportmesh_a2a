"""Build the SQLite DB from seed.sql. Idempotent: safe to re-run."""
import sqlite3
from pathlib import Path

from shared.config import get_settings


def main() -> None:
    s = get_settings()
    db = Path(s.db_path)
    db.parent.mkdir(parents=True, exist_ok=True)
    sql = (Path(__file__).parent / "seed.sql").read_text()
    con = sqlite3.connect(db)
    con.executescript(sql)
    con.commit()
    n_orders = con.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
    n_pay = con.execute("SELECT COUNT(*) FROM payments").fetchone()[0]
    con.close()
    print(f"Seeded {db}: {n_orders} orders, {n_pay} payments")


if __name__ == "__main__":
    main()
