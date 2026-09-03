"""System-level evaluation harness + metrics.

Runs each scenario end-to-end (in-process, LLM_PROVIDER=mock by default = $0) and
reports:
  * routing accuracy        — did Front Desk pick the right departments?
  * resolution rate         — did the conversation reach a resolved (non-waiting) state?
  * LLM-judged task success  — does the final reply actually resolve the issue (Haiku judge)?
  * graceful-degradation rate — did "agent down" scenarios still resolve without a hang?
  * latency                 — wall-clock per scenario.

Set LLM_PROVIDER=bedrock to score against the real model. RAGAS (Knowledge retrieval
quality) lives in ragas_collect.py + ragas_score.py (isolated env). `run_all()`
returns the metrics so the CI gate
(tests/integration/test_eval_gate.py) can assert on them at zero spend.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import yaml


def _judge(issue: str, reply: str) -> bool:
    """LLM-as-judge: did the reply resolve the issue? Haiku tier (cheap), per the
    bible. Deterministic under the mock provider so the gate runs at $0."""
    from shared.llm_client import LLMClient

    raw = LLMClient(agent="judge").complete(
        system='Grade whether this customer-support reply resolves the issue. '
               'Reply ONLY JSON: {"pass": true} or {"pass": false}.',
        messages=[{"role": "user", "text": f"Issue: {issue}\nReply: {reply}"}],
        tier="fast",
    )
    try:
        return bool(json.loads(raw).get("pass"))
    except Exception:
        return False


def _trajectory(dept: str, ctx: str) -> list[str]:
    if dept != "billing":
        return []
    from agents.billing.agent import _GRAPH
    st = _GRAPH.get_state({"configurable": {"thread_id": ctx}})
    return [e["name"] for e in (st.values.get("tool_log") or [])]


@dataclass
class ScenarioResult:
    name: str
    checks: int = 0
    passed: int = 0
    routing_checks: int = 0
    routing_ok: int = 0
    resolved_checks: int = 0
    resolved_ok: int = 0
    trajectory_checks: int = 0
    trajectory_ok: int = 0
    judged_pass: bool = False
    is_degradation: bool = False
    latency_ms: float = 0.0
    cost_usd: float = 0.0
    final_reply: str = ""


def _reseed_quiet() -> None:
    import sqlite3
    from shared.config import get_settings
    sql = Path(__file__).resolve().parent.parent / "data" / "seed.sql"
    con = sqlite3.connect(get_settings().db_path)
    con.executescript(sql.read_text())
    con.commit()
    con.close()


async def run_scenario(sc: dict) -> ScenarioResult:
    import agents.front_desk.main  # noqa: F401 (wires peers in inproc)
    from agents.front_desk.agent import handle_customer, _MEM, _BREAKER
    from agents.billing.agent import reset_state as reset_billing

    ctx = sc["name"]
    # isolate scenarios: fresh business data (refunds mutate it), conversation
    # memory, breaker, and the Billing checkpointer.
    _reseed_quiet()
    _MEM.clear(ctx)
    _BREAKER.reset()
    reset_billing()

    # scenario-level env (e.g. inject a peer/tool failure), restored afterwards
    env = sc.get("env") or {}
    saved = {k: os.environ.get(k) for k in env}
    os.environ.update({k: str(v) for k, v in env.items()})

    r = ScenarioResult(name=ctx, is_degradation=bool(sc.get("degradation")))
    last: dict = {}
    issue = sc["turns"][0]["text"]
    t0 = time.perf_counter()
    try:
        for turn in sc["turns"]:
            last = await handle_customer(turn["text"], ctx)
            if "expect_departments" in turn:
                r.checks += 1; r.routing_checks += 1
                ok = set(turn["expect_departments"]).issubset(set(last.get("departments", [])))
                r.passed += ok; r.routing_ok += ok
            if "expect_waiting_on" in turn:
                r.checks += 1
                r.passed += (last.get("waiting_on") == turn["expect_waiting_on"])
            if turn.get("expect_resolved"):
                r.checks += 1; r.resolved_checks += 1
                ok = not last.get("waiting_on")
                r.passed += ok; r.resolved_ok += ok
            if "expect_contains_any" in turn:
                r.checks += 1
                reply = last.get("reply", "").lower()
                r.passed += any(w.lower() in reply for w in turn["expect_contains_any"])
            if "expect_trajectory" in turn:
                # trajectory eval: which tools the specialist's model actually called,
                # in order (read from its checkpointed tool_log) — the final text can
                # be right for the wrong reasons; the trajectory can't.
                for dept, expected in turn["expect_trajectory"].items():
                    r.checks += 1; r.trajectory_checks += 1
                    ok = _trajectory(dept, ctx) == list(expected)
                    r.passed += ok; r.trajectory_ok += ok
    finally:
        for k, v in saved.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)

    r.latency_ms = (time.perf_counter() - t0) * 1000
    from shared.llm_client import session_cost
    r.cost_usd = round(session_cost(ctx), 6)   # per-scenario spend (the budget session)
    r.final_reply = last.get("reply", "")
    r.judged_pass = _judge(issue, r.final_reply)
    return r


@dataclass
class Metrics:
    scenarios: int = 0
    checks: int = 0
    passed: int = 0
    routing_checks: int = 0
    routing_ok: int = 0
    resolved_checks: int = 0
    resolved_ok: int = 0
    trajectory_checks: int = 0
    trajectory_ok: int = 0
    judged: int = 0
    judged_pass: int = 0
    degradation_total: int = 0
    degradation_ok: int = 0
    avg_latency_ms: float = 0.0
    p50_latency_ms: float = 0.0
    p95_latency_ms: float = 0.0
    total_cost_usd: float = 0.0
    retrieval_recall: float = 1.0
    retrieval_mrr: float = 1.0
    results: list = field(default_factory=list)

    @property
    def check_rate(self) -> float:
        return self.passed / self.checks if self.checks else 1.0

    @property
    def routing_accuracy(self) -> float:
        return self.routing_ok / self.routing_checks if self.routing_checks else 1.0

    @property
    def resolution_rate(self) -> float:
        return self.resolved_ok / self.resolved_checks if self.resolved_checks else 1.0

    @property
    def judged_success(self) -> float:
        return self.judged_pass / self.judged if self.judged else 1.0

    @property
    def degradation_rate(self) -> float:
        return self.degradation_ok / self.degradation_total if self.degradation_total else 1.0


async def run_all(reseed: bool = True) -> Metrics:
    if reseed:
        from data.seed_db import main as reseed_db
        reseed_db()  # refunds mutate the DB; start clean
    data = yaml.safe_load((Path(__file__).parent / "scenarios.yaml").read_text())
    m = Metrics()
    latencies = []
    for sc in data["scenarios"]:
        r = await run_scenario(sc)
        m.scenarios += 1
        m.checks += r.checks; m.passed += r.passed
        m.routing_checks += r.routing_checks; m.routing_ok += r.routing_ok
        m.resolved_checks += r.resolved_checks; m.resolved_ok += r.resolved_ok
        m.trajectory_checks += r.trajectory_checks; m.trajectory_ok += r.trajectory_ok
        m.judged += 1; m.judged_pass += int(r.judged_pass)
        if r.is_degradation:
            m.degradation_total += 1
            m.degradation_ok += int(r.resolved_ok > 0 or not r.resolved_checks)
        latencies.append(r.latency_ms)
        m.results.append(r)
    m.avg_latency_ms = sum(latencies) / len(latencies) if latencies else 0.0
    if latencies:
        srt = sorted(latencies)
        m.p50_latency_ms = srt[len(srt) // 2]
        m.p95_latency_ms = srt[min(len(srt) - 1, int(round(0.95 * (len(srt) - 1))))]
    m.total_cost_usd = round(sum(r.cost_usd for r in m.results), 6)
    from evals.retrieval_eval import evaluate as retrieval_eval
    rm = retrieval_eval(k=3)
    m.retrieval_recall, m.retrieval_mrr = rm.recall_at_k, rm.mrr
    return m


async def main(demo: bool = False) -> int:
    m = await run_all()
    print("=" * 64)
    for r in m.results:
        status = "PASS" if r.passed == r.checks else "PARTIAL"
        judged = "✓" if r.judged_pass else "✗"
        print(f"[{status:7}] {r.name:26} {r.passed}/{r.checks}  judge:{judged}  "
              f"{r.latency_ms:6.0f}ms  ${r.cost_usd:.4f}")
        if demo:
            print(f"            -> {r.final_reply[:90]}")
    print("=" * 64)
    print(f"scenarios:           {m.scenarios}")
    print(f"task-check success:  {m.passed}/{m.checks} ({m.check_rate*100:.0f}%)")
    print(f"routing accuracy:    {m.routing_accuracy*100:.0f}%")
    print(f"resolution rate:     {m.resolution_rate*100:.0f}%")
    print(f"tool trajectories:   {m.trajectory_ok}/{m.trajectory_checks} exact")
    print(f"LLM-judged success:  {m.judged_pass}/{m.judged} ({m.judged_success*100:.0f}%)")
    print(f"graceful degradation:{m.degradation_ok}/{m.degradation_total} ({m.degradation_rate*100:.0f}%)")
    print(f"latency avg/p50/p95: {m.avg_latency_ms:.0f} / {m.p50_latency_ms:.0f} / {m.p95_latency_ms:.0f} ms")
    print(f"total cost:          ${m.total_cost_usd:.4f}  (mock/replay = $0)")
    print(f"retrieval Recall@3:  {m.retrieval_recall*100:.0f}%   MRR: {m.retrieval_mrr:.2f}")
    return 0 if m.passed == m.checks else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main(demo="--demo" in sys.argv)))
