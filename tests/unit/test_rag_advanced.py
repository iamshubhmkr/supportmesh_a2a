"""Advanced RAG at $0: overlapping section-aware chunks, BM25, RRF fusion with a
fake dense ranker, the persisted dense index, the grader/rewrite/abstain loop,
the semantic cache, and the retrieval golden-set metrics."""
from __future__ import annotations

import json

import pytest

from agents.knowledge import rag


def test_chunks_carry_section_and_overlap():
    chunks = rag.load_chunks("data/docs", words=25, overlap=20)
    assert all(c["source"].endswith(".md") and c["section"] for c in chunks)
    returns = [c for c in chunks if c["source"] == "returns.md"]
    assert len(returns) >= 2, "a 60-word policy should split at 25 words/chunk"
    assert returns[0]["section"] == "Returns & Refunds Policy"
    # overlap: the second chunk starts with a sentence the first one ended with
    first_tail = returns[0]["text"].split(". ")[-1].strip(". ")
    assert first_tail and first_tail in returns[1]["text"]


def test_bm25_prefers_exact_terms():
    r = rag.HybridRetriever(rag.load_chunks("data/docs"))
    hits = r.search("how many days for standard delivery", k=2)
    assert hits[0]["source"] == "shipping.md" and "3-5" in hits[0]["text"]


def test_rrf_fuses_rankings():
    # doc 2 is near the top of BOTH rankings; doc 0 tops one and is absent (zero
    # score) in the other: fusion ranks the consistently-good doc 2 first.
    lexical = [(0, 5.0), (2, 4.0), (1, 1.0)]
    dense = [(2, 0.9), (1, 0.8), (0, 0.0)]
    fused = rag.rrf([lexical, dense], k=1)
    assert [idx for idx, _ in fused][0] == 2
    assert dict(fused)[0] < dict(fused)[2]      # a zero-score hit is not evidence


class _FakeEmbed:
    def __init__(self):
        self.calls = 0

    def embed(self, texts):
        self.calls += 1
        # deterministic 3-d "vectors": overweight docs mentioning 'warranty'
        return [[1.0 if "warranty" in t.lower() else 0.0, 1.0, 0.1] for t in texts]


def test_dense_index_is_persisted_and_reused(tmp_path):
    chunks = rag.load_chunks("data/docs")
    emb = _FakeEmbed()
    d1 = rag.DenseIndex(chunks, emb, str(tmp_path), "titan-v2")
    assert d1.rebuilt and emb.calls == 1
    d2 = rag.DenseIndex(chunks, emb, str(tmp_path), "titan-v2")
    assert not d2.rebuilt and emb.calls == 1, "second boot must not re-embed the corpus"
    assert json.loads(d2.path.read_text()) == d1.vecs
    # a corpus change (or model change) => a different file => rebuilt
    d3 = rag.DenseIndex(chunks[:-1], emb, str(tmp_path), "titan-v2")
    assert d3.rebuilt and d3.path != d1.path


def test_hybrid_uses_dense_signal(tmp_path):
    chunks = rag.load_chunks("data/docs")
    hybrid = rag.HybridRetriever(chunks, rag.DenseIndex(chunks, _FakeEmbed(), str(tmp_path), "m"))
    assert hybrid.backend == "bm25+titan(rrf)"
    hits = hybrid.search("coverage for defects", k=3, qvec=[1.0, 1.0, 0.1])
    assert any(h["source"] == "warranty.md" for h in hits)
    assert hybrid.query_vector("x") is not None


@pytest.mark.asyncio
async def test_grader_rewrite_and_abstain(monkeypatch):
    from agents.knowledge import agent as kn
    kn.clear_semantic_cache()
    res = await kn.handle("what is your return window?", "rag-1")
    assert res.state == "completed" and "returns.md" in res.artifact["sources"]
    assert res.artifact["chunks"] and not res.artifact.get("abstained")

    # off-corpus question: grading finds nothing, the rewrite finds nothing -> abstain
    res = await kn.handle("do you offer gift wrapping?", "rag-2")
    assert res.artifact.get("abstained") is True
    assert res.artifact["sources"] == [] and "specialist" in res.text.lower()
    assert res.artifact["rewritten_query"]  # the rewrite was attempted first


@pytest.mark.asyncio
async def test_semantic_cache_reuses_query_vector(monkeypatch):
    """With a dense index, a near-identical query hits the semantic cache — no
    second retrieval, no second answer call."""
    from agents.knowledge import agent as kn
    from shared.llm_client import LLMClient

    chunks = rag.load_chunks("data/docs")
    emb = _FakeEmbed()
    dense = rag.DenseIndex(chunks, emb, "data/index-test-cache", "m")
    monkeypatch.setattr(kn, "_retriever", rag.HybridRetriever(chunks, dense))
    kn.clear_semantic_cache()
    calls = {"n": 0}
    real = LLMClient.complete

    def counting(self, *a, **k):
        calls["n"] += 1
        return real(self, *a, **k)

    monkeypatch.setattr(LLMClient, "complete", counting)
    r1 = await kn.handle("is liquid damage covered by warranty?", "sc-1")
    assert not r1.artifact.get("cached")
    n_after_first = calls["n"]
    r2 = await kn.handle("does the warranty cover liquid damage?", "sc-2")
    assert r2.artifact.get("cached") is True and r2.text == r1.text
    assert calls["n"] == n_after_first, "cached answer must not call the model"
    import shutil
    shutil.rmtree("data/index-test-cache", ignore_errors=True)


def test_retrieval_golden_metrics():
    from evals.retrieval_eval import evaluate
    m = evaluate(k=3)
    assert m.recall_at_k >= 0.9, m.misses
    assert m.mrr >= 0.8
