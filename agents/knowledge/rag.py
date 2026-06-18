"""Retrieval for the Knowledge Agent.

Prefers ChromaDB + sentence-transformers (local, free). If those aren't
installed (e.g. minimal CI), falls back to a pure-Python TF-IDF cosine
retriever so the agent still works. Either way: NO Bedrock embeddings.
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


class _ChromaRetriever:
    """Local sentence-transformers embeddings into an in-memory Chroma collection."""

    def __init__(self, chunks: list[dict]):
        import chromadb
        from sentence_transformers import SentenceTransformer

        self.model = SentenceTransformer("all-MiniLM-L6-v2")
        self.client = chromadb.Client()
        self.col = self.client.get_or_create_collection("policies")
        embeds = self.model.encode([c["text"] for c in chunks]).tolist()
        self.col.add(
            ids=[c["id"] for c in chunks],
            embeddings=embeds,
            documents=[c["text"] for c in chunks],
            metadatas=[{"source": c["source"]} for c in chunks],
        )

    def search(self, query: str, k: int = 3) -> list[dict]:
        q = self.model.encode([query]).tolist()
        res = self.col.query(query_embeddings=q, n_results=k)
        out = []
        for doc, meta, dist in zip(res["documents"][0], res["metadatas"][0], res["distances"][0]):
            out.append({"text": doc, "source": meta["source"], "score": 1.0 - dist})
        return out


def build_retriever():
    import structlog
    log = structlog.get_logger("knowledge.rag")
    chunks = _load_docs(get_settings().docs_path)
    try:
        retriever = _ChromaRetriever(chunks)   # preferred: real local embeddings
        log.info("retriever", backend="chroma+sentence-transformers", chunks=len(chunks))
        return retriever
    except Exception as e:                      # fallback: zero extra deps — but say so
        log.warning("retriever_fallback", backend="tfidf", reason=str(e), chunks=len(chunks))
        return _TfidfRetriever(chunks)
