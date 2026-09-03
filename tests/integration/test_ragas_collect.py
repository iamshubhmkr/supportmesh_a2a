"""The RAGAS collect step (main env) must build a well-formed dataset at $0.

Scoring itself runs in the isolated .venv-eval with a Bedrock judge (see
evals/README.ipynb); here we just gate that the Knowledge agent produces the rows
RAGAS needs — question, answer, retrieved contexts, ground truth.
"""
import pytest

from evals.ragas_collect import collect


@pytest.mark.asyncio
async def test_collect_builds_ragas_rows():
    rows = await collect()
    assert len(rows) >= 3
    for r in rows:
        assert r["question"] and r["answer"]
        assert isinstance(r["contexts"], list) and r["contexts"]
        assert r["ground_truth"]
