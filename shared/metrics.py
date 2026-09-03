"""Tiny process-local metrics registry, exposed in Prometheus text format.

Traces show ONE request; metrics show the fleet: request rate, tail latency,
token throughput, cache hit ratio, breaker state. No prometheus_client
dependency — the exposition format is a few lines of text, and keeping the
service light is doctrine.

INTERVIEW NOTE: counters + histograms are the third pillar next to logs and
traces. The histogram buckets are fixed so p50/p95 can be derived server-side
(histogram_quantile) without the process keeping every sample.
"""
from __future__ import annotations

import threading
from collections import defaultdict

_LOCK = threading.Lock()
_COUNTERS: dict[tuple[str, tuple[tuple[str, str], ...]], float] = defaultdict(float)
_GAUGES: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}
_HISTS: dict[tuple[str, tuple[tuple[str, str], ...]], list[int]] = {}
_HIST_SUM: dict[tuple[str, tuple[tuple[str, str], ...]], float] = defaultdict(float)
_HELP: dict[str, str] = {}

# seconds; covers a 5ms cache hit to a 60s stuck Bedrock call
BUCKETS = (0.005, 0.025, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60)


def _key(name: str, labels: dict | None):
    return name, tuple(sorted((labels or {}).items()))


def describe(name: str, help_text: str) -> None:
    _HELP[name] = help_text


def inc(name: str, value: float = 1.0, **labels) -> None:
    with _LOCK:
        _COUNTERS[_key(name, labels)] += value


def set_gauge(name: str, value: float, **labels) -> None:
    with _LOCK:
        _GAUGES[_key(name, labels)] = value


def observe(name: str, seconds: float, **labels) -> None:
    k = _key(name, labels)
    with _LOCK:
        if k not in _HISTS:
            _HISTS[k] = [0] * (len(BUCKETS) + 1)
        for i, b in enumerate(BUCKETS):
            if seconds <= b:
                _HISTS[k][i] += 1
        _HISTS[k][-1] += 1  # +Inf
        _HIST_SUM[k] += seconds


def _fmt_labels(labels: tuple[tuple[str, str], ...], extra: str = "") -> str:
    parts = [f'{k}="{v}"' for k, v in labels]
    if extra:
        parts.append(extra)
    return "{" + ",".join(parts) + "}" if parts else ""


def render() -> str:
    """Prometheus text exposition."""
    out: list[str] = []
    with _LOCK:
        seen: set[str] = set()

        def header(name: str, kind: str) -> None:
            if name not in seen:
                seen.add(name)
                out.append(f"# HELP {name} {_HELP.get(name, name)}")
                out.append(f"# TYPE {name} {kind}")

        for (name, labels), v in sorted(_COUNTERS.items()):
            header(name, "counter")
            out.append(f"{name}{_fmt_labels(labels)} {v:g}")
        for (name, labels), v in sorted(_GAUGES.items()):
            header(name, "gauge")
            out.append(f"{name}{_fmt_labels(labels)} {v:g}")
        for (name, labels), counts in sorted(_HISTS.items()):
            header(name, "histogram")
            for i, b in enumerate(BUCKETS):
                le = f"le=\"{b}\""
                out.append(f"{name}_bucket{_fmt_labels(labels, le)} {counts[i]}")
            inf = 'le="+Inf"'
            out.append(f"{name}_bucket{_fmt_labels(labels, inf)} {counts[-1]}")
            out.append(f"{name}_count{_fmt_labels(labels)} {counts[-1]}")
            out.append(f"{name}_sum{_fmt_labels(labels)} {_HIST_SUM[(name, labels)]:g}")
    return "\n".join(out) + "\n"


def reset() -> None:
    with _LOCK:
        _COUNTERS.clear()
        _GAUGES.clear()
        _HISTS.clear()
        _HIST_SUM.clear()


describe("supportmesh_llm_calls_total", "LLM calls by agent, model and outcome (hit=cache)")
describe("supportmesh_llm_tokens_total", "Tokens by agent and direction (input/output/cache_read)")
describe("supportmesh_llm_latency_seconds", "LLM call latency by agent")
describe("supportmesh_delegation_latency_seconds", "Front Desk -> peer round trip by department and state")
describe("supportmesh_tool_calls_total", "MCP tool calls by agent, tool and outcome")
describe("supportmesh_circuit_open", "1 when the breaker for a peer is open")
describe("supportmesh_turns_total", "Customer turns handled by Front Desk, by outcome")
