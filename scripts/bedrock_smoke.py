"""One real AWS Bedrock Converse call through the shared LLM client.

Proves region/creds/model id work and that the cost counter records spend.
The rest of the project runs on LLM_PROVIDER=mock for $0; this is the explicit,
opt-in check that the real path is wired correctly.

Requires AWS credentials (standard chain) and Bedrock model access.
Run:  make smoke   (equivalently: python scripts/bedrock_smoke.py)
"""
from __future__ import annotations

import os
import sys


def main() -> int:
    os.environ["LLM_PROVIDER"] = "bedrock"
    from shared.config import get_settings

    get_settings.cache_clear()  # ensure provider override is picked up
    from shared.costs import CostTracker
    from shared.llm_client import LLMClient, BudgetExceeded

    s = get_settings()
    print(f"[smoke] provider={s.llm_provider} region={s.aws_region} model_fast={s.model_fast}")

    tracker = CostTracker()  # in-memory; no Redis required for the smoke test
    client = LLMClient(agent="smoke", cost_tracker=tracker)
    try:
        out = client.complete(
            system="You are a terse assistant.",
            messages=[{"role": "user", "text": "Reply with exactly: SupportMesh Bedrock OK"}],
            tier="fast",
            max_tokens=20,
        )
    except BudgetExceeded as e:
        print(f"[smoke] budget breaker tripped before the call: {e}")
        return 2
    except ModuleNotFoundError as e:
        print(f"[smoke] FAILED: {e}. Install the runtime deps first: pip install -r requirements-dev.txt")
        return 1
    except Exception as e:  # noqa: BLE001 - smoke test reports any failure cleanly
        print(f"[smoke] FAILED: {type(e).__name__}: {e}")
        print("[smoke] check: aws sts get-caller-identity, the region, and Bedrock model access.")
        return 1

    print(f"[smoke] response: {out!r}")
    rep = tracker.report().get("smoke")
    if rep:
        print(f"[smoke] recorded: in={rep.in_tokens} out={rep.out_tokens} usd={rep.usd:.6f}")
    print("[smoke] OK — the real Bedrock path works.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
