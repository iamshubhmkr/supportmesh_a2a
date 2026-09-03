"""Retrieval for the Knowledge Agent — hybrid, persisted, dependency-free.

Pipeline:
  chunk   -> sentence-aligned windows with overlap; each chunk carries its
             source file and section heading (the citation metadata)
  lexical -> BM25 over the chunks (always; exact terms like '30 days', SKUs)
  dense   -> Bedrock Titan vectors + cosine (production); persisted to
             RAG_INDEX_DIR keyed by a content+model hash so a restart does NOT
             re-embed the corpus (that was Titan spend + latency on every boot)
  fuse    -> Reciprocal Rank Fusion of the two rankings (no score calibration
             needed between BM25 and cosine — ranks only)

Mock/offline ($0): BM25 alone. A hashed bag-of-words "dense" vector adds noise
rather than signal, so the hybrid path is exercised by unit tests with a fake
dense retriever instead. No torch / sentence-transformers / vector DB.

INTERVIEW NOTE: hybrid + RRF is the standard first answer to "how would you
improve retrieval"; dense alone misses exact tokens, lexical alone misses
paraphrase. RRF is chosen over weighted score sums because the two scores live
on different scales.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from pathlib import Path

from shared.config import get_settings

_SENT = re.compile(r"(?<=[.!?])\s+")


# ---- chunking -------------------------------------------------------------------
def _chunk_section(text: str, words: int, overlap: int) -> list[str]:
    sents = [s.strip() for s in _SENT.split(text.replace("\n", " ")) if s.strip()]
    chunks: list[str] = []
    cur: list[str] = []
    cur_words = 0
    for s in sents:
        n = len(s.split())
        if cur and cur_words + n > words:
            chunks.append(" ".join(cur))
            # keep the trailing sentences that fit in the overlap window
            keep: list[str] = []
            kept = 0
            for prev in reversed(cur):
                pw = len(prev.split())
                if kept + pw > overlap:
                    break
                keep.insert(0, prev)
                kept += pw
            cur, cur_words = keep, kept
        cur.append(s)
        cur_words += n
    if cur:
        chunks.append(" ".join(cur))
    return chunks


def load_chunks(docs_path: str, words: int | None = None, overlap: int | None = None) -> list[dict]:
    """[{id, source, section, text}] — sections split on markdown headings, then
    sentence-aligned windows with overlap inside each section."""
    s = get_settings()
    words = words or s.rag_chunk_words
    overlap = overlap if overlap is not None else s.rag_chunk_overlap_words
    chunks: list[dict] = []

    def flush(p: Path, section: str, body: list[str]) -> None:
        text = "\n".join(body).strip()
        if not text:
            return
        for i, c in enumerate(_chunk_section(text, words, overlap)):
            chunks.append({"id": f"{p.stem}:{section}:{i}", "source": p.name,
                           "section": section, "text": c})

    for p in sorted(Path(docs_path).glob("*.md")):
        section = p.stem
        body: list[str] = []
        for line in p.read_text().splitlines():
            if line.startswith("#"):
                flush(p, section, body)
                body = []
                section = line.lstrip("#").strip()
            else:
                body.append(line)
        flush(p, section, body)
    return chunks


# ---- lexical: BM25 ---------------------------------------------------------------
# WHY stopwords: with a small corpus, filler words ("for", "how") dominate BM25's
# tf; dropping them from both documents and queries is standard practice.
_STOP = {"a", "an", "the", "and", "or", "of", "to", "in", "on", "for", "is", "are", "be",
         "it", "its", "my", "i", "you", "your", "we", "our", "do", "does", "did", "can",
         "how", "what", "when", "where", "which", "who", "why", "many", "much", "have",
         "has", "with", "this", "that", "by", "at", "as", "if", "not", "no", "so", "me",
         "please", "will", "would", "get", "got", "any", "some", "there", "here", "about"}


def _tokenize(s: str) -> list[str]:
    toks = [t for t in re.findall(r"[a-z0-9]+", s.lower()) if t not in _STOP]
    out = []
    for t in toks:
        # crude stemming so 'return' matches 'returns'/'returned'
        for suf in ("able", "ing", "ed", "s"):
            if len(t) > len(suf) + 2 and t.endswith(suf):
                t = t[: -len(suf)]
                # 'shipped' -> 'shipp' -> 'ship' (undo the doubled consonant)
                if len(t) > 3 and t[-1] == t[-2] and t[-1] not in "aeiouls":
                    t = t[:-1]
                break
        out.append(t)
    return out


class BM25:
    def __init__(self, chunks: list[dict], k1: float = 1.5, b: float = 0.75):
        self.chunks = chunks
        self.k1, self.b = k1, b
        self.docs = [_tokenize(c["text"]) for c in chunks]
        self.avgdl = (sum(len(d) for d in self.docs) / len(self.docs)) if self.docs else 1.0
        df: dict[str, int] = {}
        for d in self.docs:
            for t in set(d):
                df[t] = df.get(t, 0) + 1
        n = len(self.docs)
        self.idf = {t: math.log(1 + (n - c + 0.5) / (c + 0.5)) for t, c in df.items()}
        self.tf = [{t: d.count(t) for t in set(d)} for d in self.docs]

    def rank(self, query: str) -> list[tuple[int, float]]:
        q = _tokenize(query)
        scores = []
        for i, d in enumerate(self.docs):
            dl = len(d) or 1
            sc = 0.0
            for t in q:
                f = self.tf[i].get(t, 0)
                if not f:
                    continue
                sc += self.idf.get(t, 0.0) * (f * (self.k1 + 1)) / (
                    f + self.k1 * (1 - self.b + self.b * dl / self.avgdl))
            scores.append((i, sc))
        return sorted(scores, key=lambda x: x[1], reverse=True)


# ---- dense: Titan + persisted vectors ---------------------------------------------
class DenseIndex:
    def __init__(self, chunks: list[dict], embed_client, index_dir: str, model_id: str):
        from shared.embeddings import cosine
        self._cos = cosine
        self.chunks = chunks
        self._client = embed_client
        key = hashlib.sha256((model_id + "\n" + "\n".join(c["text"] for c in chunks)).encode()).hexdigest()[:16]
        path = Path(index_dir) / f"titan-{key}.json"
        if path.exists():
            self.vecs = json.loads(path.read_text())
            self.rebuilt = False
        else:
            self.vecs = embed_client.embed([c["text"] for c in chunks])
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(self.vecs))
            self.rebuilt = True
        self.path = path

    def embed_query(self, query: str) -> list[float]:
        return self._client.embed([query])[0]

    def rank(self, qvec: list[float]) -> list[tuple[int, float]]:
        scored = [(i, self._cos(qvec, v)) for i, v in enumerate(self.vecs)]
        return sorted(scored, key=lambda x: x[1], reverse=True)


# ---- fusion --------------------------------------------------------------------------
def rrf(rankings: list[list[tuple[int, float]]], k: int = 60) -> list[tuple[int, float]]:
    """Reciprocal Rank Fusion: score(d) = sum over rankings of 1/(k + rank)."""
    fused: dict[int, float] = {}
    for ranking in rankings:
        for rank, (idx, score) in enumerate(ranking, start=1):
            if score <= 0:
                continue  # a zero-score lexical hit is not evidence
            fused[idx] = fused.get(idx, 0.0) + 1.0 / (k + rank)
    return sorted(fused.items(), key=lambda x: x[1], reverse=True)


# ---- the retriever ---------------------------------------------------------------------
class HybridRetriever:
    """BM25 (+ dense when available) with RRF. `search` returns chunks with
    metadata; `query_vector` exposes the embedding so the agent's semantic cache
    can reuse it instead of paying for a second Titan call."""

    def __init__(self, chunks: list[dict], dense: DenseIndex | None = None):
        self.chunks = chunks
        self.bm25 = BM25(chunks)
        self.dense = dense
        self.backend = "bm25+titan(rrf)" if dense else "bm25"

    def query_vector(self, query: str) -> list[float] | None:
        return self.dense.embed_query(query) if self.dense else None

    def search(self, query: str, k: int = 3, qvec: list[float] | None = None) -> list[dict]:
        rankings = [self.bm25.rank(query)]
        if self.dense is not None:
            rankings.append(self.dense.rank(qvec or self.dense.embed_query(query)))
        fused = rrf(rankings)
        hits = [{**self.chunks[i], "score": round(sc, 5)} for i, sc in fused[:k]]
        return hits or [{**self.chunks[0], "score": 0.0}] if self.chunks else []


def build_retriever() -> HybridRetriever:
    """Hybrid (BM25 + Titan, RRF) in production; BM25 alone in mock mode."""
    import structlog
    log = structlog.get_logger("knowledge.rag")
    s = get_settings()
    chunks = load_chunks(s.docs_path)
    dense = None
    if s.llm_provider == "bedrock":
        try:
            from shared.embeddings import EmbeddingsClient
            dense = DenseIndex(chunks, EmbeddingsClient(agent="knowledge", session="knowledge-index"),
                               s.rag_index_dir, s.embed_model)
            log.info("dense_index", path=str(dense.path), rebuilt=dense.rebuilt, chunks=len(chunks))
        except Exception as e:  # noqa: BLE001 - never let retrieval hard-fail
            log.warning("dense_index_unavailable", reason=str(e), fallback="bm25")
    r = HybridRetriever(chunks, dense)
    log.info("retriever", backend=r.backend, chunks=len(chunks))
    return r
