"""RAGAS evaluation for the Knowledge Agent's retrieval quality.

Scoped deliberately to ONE agent: RAGAS measures faithfulness / answer
relevancy / context precision of a RAG response. It cannot evaluate a *mesh*;
that's what run_e2e.py is for. Needs LLM_PROVIDER=bedrock for meaningful
judge scores (RAGAS uses an LLM judge); with the mock provider it only
exercises the wiring.
"""
from __future__ import annotations

import asyncio

EVAL_SET = [
    {"question": "How long do I have to return an item?",
     "ground_truth": "30 days from delivery for a full refund."},
    {"question": "When do I get a tracking number?",
     "ground_truth": "Once the order ships and leaves the warehouse."},
    {"question": "Is liquid damage covered by warranty?",
     "ground_truth": "No, physical or liquid damage is not covered."},
]


async def _collect():
    from agents.knowledge.agent import handle, _get_retriever
    rows = []
    for ex in EVAL_SET:
        res = await handle(ex["question"], "ragas")
        hits = _get_retriever().search(ex["question"], k=3)
        rows.append({
            "question": ex["question"],
            "answer": res.text,
            "contexts": [h["text"] for h in hits],
            "ground_truth": ex["ground_truth"],
        })
    return rows


def main() -> None:
    rows = asyncio.run(_collect())
    try:
        from datasets import Dataset
        from ragas import evaluate
        from ragas.metrics import faithfulness, answer_relevancy, context_precision
        ds = Dataset.from_list(rows)
        result = evaluate(ds, metrics=[faithfulness, answer_relevancy, context_precision])
        print(result)
    except Exception as e:
        print(f"[ragas unavailable or no judge LLM: {e}]")
        print("Collected eval rows (wiring verified):")
        for r in rows:
            print(f"  Q: {r['question']}\n     ctxs={len(r['contexts'])} ans={r['answer'][:60]}")


if __name__ == "__main__":
    main()
