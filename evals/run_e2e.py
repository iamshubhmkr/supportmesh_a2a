"""System-level evaluation harness.

Runs each scenario end-to-end (in-process) and scores:
  * routing accuracy      - did Front Desk pick the right departments?
  * negotiation correctness - did input_required happen where expected?
  * resolution rate       - did the conversation reach a resolved state?

Runs with LLM_PROVIDER=mock by default (free). Set LLM_PROVIDER=bedrock to
score against the real model. RAGAS (retrieval quality of the Knowledge Agent)
lives in ragas_knowledge.py.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import yaml

import agents.front_desk.main  # noqa: F401 (wires peers in inproc)
from agents.front_desk.agent import handle_customer, _MEM as FD_MEM


async def run_scenario(sc: dict) -> dict:
    ctx = sc["name"]
    FD_MEM.pop(ctx, None)
    checks, passed = 0, 0
    last = {}
    for turn in sc["turns"]:
        last = await handle_customer(turn["text"], ctx)
        if "expect_departments" in turn:
            checks += 1
            got = set(last.get("departments", []))
            if set(turn["expect_departments"]).issubset(got):
                passed += 1
        if "expect_waiting_on" in turn:
            checks += 1
            if last.get("waiting_on") == turn["expect_waiting_on"]:
                passed += 1
        if turn.get("expect_resolved"):
            checks += 1
            if not last.get("waiting_on"):
                passed += 1
        if "expect_contains_any" in turn:
            checks += 1
            reply = last.get("reply", "").lower()
            if any(w.lower() in reply for w in turn["expect_contains_any"]):
                passed += 1
    return {"name": sc["name"], "checks": checks, "passed": passed,
            "final_reply": last.get("reply", "")}


async def main(demo: bool = False) -> int:
    # Reset business data so the run is repeatable (refunds mutate the DB).
    from data.seed_db import main as reseed
    reseed()
    data = yaml.safe_load((Path(__file__).parent / "scenarios.yaml").read_text())
    total_c = total_p = 0
    print("=" * 60)
    for sc in data["scenarios"]:
        r = await run_scenario(sc)
        total_c += r["checks"]; total_p += r["passed"]
        status = "PASS" if r["passed"] == r["checks"] else "PARTIAL"
        print(f"[{status}] {r['name']:28} {r['passed']}/{r['checks']}")
        if demo:
            print(f"    -> {r['final_reply'][:100]}")
    print("=" * 60)
    rate = (total_p / total_c * 100) if total_c else 0
    print(f"Task-check success: {total_p}/{total_c} ({rate:.0f}%)")
    return 0 if total_p == total_c else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main(demo="--demo" in sys.argv)))
