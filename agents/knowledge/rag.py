"""Retrieval for the Knowledge Agent.

Production: Bedrock Titan embeddings (shared/embeddings.py) + in-memory cosine — no
local model download. Mock/offline: a dependency-free TF-IDF lexical retriever, so
tests run $0 and offline. No torch / sentence-transformers / chromadb.
"""
from __future__ import annotations

import math
import re
from pathlib import Path

from shared.config import get_settings


def _load_docs(docs_path: str) -> list[dict]:
    chunks: list[dict] = []
    for p in sorted(Path(docs_path).glob("*.md")):
        text = p.read_text()
        # naive paragraph chunking — sufficient for short policy docs
        for i, para in enumerate(b.strip() for b in text.split("\n\n") if b.strip()):
            chunks.append({"id": f"{p.stem}-{i}", "source": p.name, "text": para})
    return chunks


def _tokenize(s: str) -> list[str]:
    toks = re.findall(r"[a-z0-9]+", s.lower())
    # crude stemming so 'return' matches 'returns'/'returned' in the fallback
    out = []
    for t in toks:
        for suf in ("able", "ing", "ed", "s"):
            if len(t) > len(suf) + 2 and t.endswith(suf):
                t = t[: -len(suf)]
                break
        out.append(t)
    return out


class _TfidfRetriever:
    """Dependency-free fallback. Good enough for a small policy corpus."""

    def __init__(self, chunks: list[dict]):
        self.chunks = chunks
        self.docs_tokens = [_tokenize(c["text"]) for c in chunks]
        df: dict[str, int] = {}
        for toks in self.docs_tokens:
            for t in set(toks):
                df[t] = df.get(t, 0) + 1
        n = len(chunks) or 1
        self.idf = {t: math.log(1 + n / (1 + c)) for t, c in df.items()}
        self.doc_vecs = [self._vec(toks) for toks in self.docs_tokens]

    def _vec(self, toks: list[str]) -> dict[str, float]:
        tf: dict[str, float] = {}
        for t in toks:
            tf[t] = tf.get(t, 0) + 1
        return {t: (c / len(toks)) * self.idf.get(t, 0.0) for t, c in tf.items()} if toks else {}

    @staticmethod
    def _cos(a: dict[str, float], b: dict[str, float]) -> float:
        common = set(a) & set(b)
        num = sum(a[t] * b[t] for t in common)
        da = math.sqrt(sum(v * v for v in a.values()))
        db = math.sqrt(sum(v * v for v in b.values()))
        return num / (da * db) if da and db else 0.0

    def search(self, query: str, k: int = 3) -> list[dict]:
        q = self._vec(_tokenize(query))
        scored = sorted(
            ({**c, "score": self._cos(q, v)} for c, v in zip(self.chunks, self.doc_vecs)),
            key=lambda c: c["score"], reverse=True,
        )
        return [c for c in scored[:k] if c["score"] > 0] or scored[:1]


class _BedrockRetriever:
    """Bedrock Titan embeddings + in-memory cosine search.

    No local model download — embedding is a Bedrock API call (shared/embeddings.py).
    The corpus is small, so an in-memory vector list beats standing up a vector DB.
    """

    def __init__(self, chunks: list[dict]):
        from shared.embeddings import EmbeddingsClient
        self.chunks = chunks
        self._client = EmbeddingsClient(agent="knowledge", session="knowledge-index")
        self.vecs = self._client.embed([c["text"] for c in chunks])

    def search(self, query: str, k: int = 3) -> list[dict]:
        from shared.embeddings import EmbeddingsClient, cosine
        q = EmbeddingsClient(agent="knowledge").embed([query])[0]
        scored = sorted(
            ({**c, "score": cosine(q, v)} for c, v in zip(self.chunks, self.vecs)),
            key=lambda c: c["score"], reverse=True,
        )
        return [c for c in scored[:k] if c["score"] > 0] or scored[:1]


def build_retriever():
    """Bedrock Titan embeddings in production; a dependency-free lexical retriever in
    mock mode (offline, $0, and good enough for the small policy corpus)."""
    import structlog
    log = structlog.get_logger("knowledge.rag")
    s = get_settings()
    chunks = _load_docs(s.docs_path)
    if s.llm_provider == "bedrock":
        try:
            retriever = _BedrockRetriever(chunks)
            log.info("retriever", backend="bedrock-titan", chunks=len(chunks))
            return retriever
        except Exception as e:  # noqa: BLE001 - never let retrieval hard-fail
            log.warning("retriever_fallback", backend="tfidf", reason=str(e), chunks=len(chunks))
    else:
        log.info("retriever", backend="tfidf(mock)", chunks=len(chunks))
    return _TfidfRetriever(chunks)
