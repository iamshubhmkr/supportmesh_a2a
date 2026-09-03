"""Per-agent spend report from the Redis cost counters.

Always exits cleanly: if Redis is unavailable it says so rather than crashing
(the rule: `make costs` must always work).
"""
from __future__ import annotations

import sys


def main() -> int:
    from shared.config import get_settings
    from shared.costs import CostTracker

    try:
        import redis
        r = redis.from_url(get_settings().redis_url, socket_connect_timeout=1)
        r.ping()
    except Exception as e:  # noqa: BLE001 - report any connection problem cleanly
        print(f"[costs] Redis unavailable ({e}); no counters to report.")
        print("[costs] counters accrue in Redis when the mesh runs with REDIS_URL set.")
        return 0

    report = CostTracker(r).report()
    if not report:
        print("[costs] no spend recorded yet.")
        return 0

    print(f"{'agent':14}{'calls':>7}{'in_tok':>11}{'out_tok':>11}{'cache_rd':>10}{'usd':>11}")
    total = 0.0
    for name, u in sorted(report.items()):
        print(f"{name:14}{u.calls:>7}{u.in_tokens:>11}{u.out_tokens:>11}"
              f"{u.cache_read_tokens:>10}{u.usd:>11.4f}")
        total += u.usd
    print(f"{'TOTAL':14}{'':>7}{'':>11}{'':>11}{'':>10}{total:>11.4f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
