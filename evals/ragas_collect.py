"""Collect the Knowledge agent's RAG outputs into a dataset for RAGAS scoring.

Runs in the MAIN env (it needs the agent runtime). Writes evals/ragas_dataset.json,
which evals/ragas_score.py then scores in the isolated .venv-eval.

WHY the split: ragas pins an old langchain that conflicts with the agents' langchain
1.x stack (via langgraph 1.x), so the two can't share one environment. They
communicate through the JSON file instead — see evals/README.ipynb.

Runs at $0 under LLM_PROVIDER=mock (it just exercises retrieval + records answers);
the scoring step is where the LLM judge (Bedrock) is needed.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

# Grounded in data/docs/{returns,shipping,warranty}.md
EVAL_SET = [
    {"question": "How long do I have to return an item?",
     "ground_truth": "30 days from delivery for a full refund."},
    {"question": "How are refunds issued and how long do they take?",
     "ground_truth": "To the original payment method within 5-7 business days."},
    {"question": "When do I get a tracking number?",
     "ground_truth": "Once the order ships and leaves the warehouse."},
    {"question": "Is liquid damage covered by warranty?",
     "ground_truth": "No, physical or liquid damage is not covered."},
    {"question": "How long is the standard warranty?",
     "ground_truth": "Electronics carry a standard manufacturer warranty."},
]

DATASET_PATH = Path(__file__).parent / "ragas_dataset.json"


async def collect() -> list[dict]:
    from agents.knowledge.agent import handle, _get_retriever

    rows = []
    for ex in EVAL_SET:
        result = await handle(ex["question"], "ragas-collect")
        hits = _get_retriever().search(ex["question"], k=3)
        rows.append({
            "question": ex["question"],
            "answer": result.text,
            "contexts": [h["text"] for h in hits],
            "ground_truth": ex["ground_truth"],
        })
    return rows


def main() -> None:
    rows = asyncio.run(collect())
    DATASET_PATH.write_text(json.dumps(rows, indent=2))
    print(f"wrote {len(rows)} rows -> {DATASET_PATH}")
    print("next: make ragas-score   (runs in .venv-eval; needs AWS creds for the judge)")


if __name__ == "__main__":
    main()
