"""Retrieval quality of the Knowledge agent at $0: Recall@k and MRR over a
golden set keyed on (source doc, required phrase). Runs in the main env with
whatever retriever the provider gives (BM25 in mock; hybrid BM25+Titan live).

RAGAS (ragas_collect/ragas_score) judges the *answers*; this judges *retrieval*,
which is the layer you actually tune (chunking, hybrid, fusion)."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import yaml

GOLDEN = Path(__file__).parent / "retrieval_golden.yaml"


@dataclass
class RetrievalMetrics:
    items: int = 0
    recall_at_k: float = 0.0
    mrr: float = 0.0
    k: int = 3
    misses: list[str] = field(default_factory=list)


def evaluate(k: int = 3, retriever=None) -> RetrievalMetrics:
    from agents.knowledge.agent import _get_retriever

    r = retriever or _get_retriever()
    items = yaml.safe_load(GOLDEN.read_text())["items"]
    m = RetrievalMetrics(items=len(items), k=k)
    hits_at_k = 0
    rr_sum = 0.0
    for it in items:
        hits = r.search(it["question"], k=k)
        rank = next((i for i, h in enumerate(hits, start=1)
                     if h["source"] == it["source"] and it["phrase"].lower() in h["text"].lower()),
                    None)
        if rank is not None:
            hits_at_k += 1
            rr_sum += 1.0 / rank
        else:
            m.misses.append(it["question"])
    m.recall_at_k = hits_at_k / len(items) if items else 1.0
    m.mrr = rr_sum / len(items) if items else 1.0
    return m


if __name__ == "__main__":
    res = evaluate()
    print(f"retrieval  Recall@{res.k}: {res.recall_at_k:.2f}   MRR: {res.mrr:.2f}   "
          f"({res.items} items)")
    for q in res.misses:
        print(f"  miss: {q}")
