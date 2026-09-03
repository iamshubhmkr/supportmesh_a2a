"""Knowledge Agent internals: deliberately framework-free (plain loop).

Proves A2A doesn't care what's inside an agent. The loop is *agentic RAG*
without a framework:

  semantic cache? -> retrieve (hybrid) -> GRADE the chunks -> none relevant?
      -> rewrite the query once -> retrieve again -> still none? -> ABSTAIN
  -> answer ONLY from the graded context, with citations -> cache it

INTERVIEW NOTE: the grader is what turns "top-k and pray" into corrective RAG —
the agent checks its own evidence before answering, and says "not covered"
rather than inventing policy. The semantic cache reuses the retrieval query
vector, so a paraphrased repeat costs no Titan call and no Haiku call.
"""
from __future__ import annotations

import asyncio
import time

from pydantic import BaseModel, Field

from shared.a2a_common import register_peer
from shared.config import get_settings
from shared.llm_client import LLMClient, StructuredOutputError
from shared.schemas import DelegationResult
from agents.knowledge.rag import build_retriever, _tokenize
from agents.knowledge.card import card as _card

_retriever = None


def _get_retriever():
    global _retriever
    if _retriever is None:
        _retriever = build_retriever()
    return _retriever


_FILLER = {"what", "your", "have", "does", "with", "this", "that", "about", "tell",
           "please", "there", "when", "where", "which", "will", "would", "could",
           "should", "much", "many", "some", "want", "need", "help", "know"}

# WHY this wording: an honest abstention is a *resolution* ("not covered, here's
# who can help"), not a failure, so it must not read like a broken service.
ABSTAIN_TEXT = ("This isn't covered in our policy documents, so I won't guess: a support "
                "specialist can confirm it for you.")


# ---- grading (structured output; lexical stand-in under mock) ------------------
class Grades(BaseModel):
    """Which retrieved chunks actually help answer the question."""
    relevant_ids: list[str] = Field(description="ids of chunks that contain information "
                                                "needed to answer; empty if none do.")


def _grade(question: str, hits: list[dict], context_id: str) -> list[dict]:
    llm = LLMClient(agent="knowledge", session=context_id)
    if get_settings().llm_provider == "mock":
        # $0 stand-in: a chunk is relevant if it shares a content word (>=4 chars,
        # not filler) with the question. Real Bedrock grades semantically.
        q = {t for t in _tokenize(question) if len(t) >= 4 and t not in _FILLER}
        return [h for h in hits if q & set(_tokenize(h["text"]))]
    listing = "\n".join(f"[{h['id']}] {h['text']}" for h in hits)
    try:
        ids = set(llm.complete_structured(
            system="Grade retrieved policy chunks for a support question. Keep only "
                   "chunks that contain information needed to answer it.",
            messages=[{"role": "user", "text": f"Question: {question}\n\nChunks:\n{listing}"}],
            schema=Grades, tier="fast").relevant_ids)
    except StructuredOutputError:
        return hits  # grading failed: fall back to ungraded context rather than abstain
    return [h for h in hits if h["id"] in ids]


def _rewrite(question: str, context_id: str) -> str:
    if get_settings().llm_provider == "mock":
        # drop filler so BM25 sees the content words
        stop = {"what", "is", "your", "the", "a", "an", "do", "i", "can", "you", "me",
                "please", "about", "tell", "of", "to", "how", "many", "have"}
        return " ".join(w for w in question.split() if w.lower().strip("?,.") not in stop) or question
    return LLMClient(agent="knowledge", session=context_id).complete(
        system="Rewrite this customer question as a short keyword search query over "
               "policy documents (returns, shipping, warranty). Output only the query.",
        messages=[{"role": "user", "text": question}], tier="fast", max_tokens=40)


# ---- semantic cache (per process; reuses the retrieval query vector) -----------
_SEM_CACHE: list[tuple[list[float], float, dict]] = []   # (vec, expires_at, artifact)


def _sem_get(qvec: list[float] | None) -> dict | None:
    s = get_settings()
    if qvec is None or s.semantic_cache_threshold <= 0:
        return None
    from shared.embeddings import cosine
    now = time.time()
    best, best_sim = None, 0.0
    for vec, exp, art in _SEM_CACHE:
        if exp < now:
            continue
        sim = cosine(qvec, vec)
        if sim > best_sim:
            best, best_sim = art, sim
    return best if best is not None and best_sim >= s.semantic_cache_threshold else None


def _sem_put(qvec: list[float] | None, artifact: dict) -> None:
    if qvec is None or get_settings().semantic_cache_threshold <= 0:
        return
    _SEM_CACHE.append((qvec, time.time() + get_settings().semantic_cache_ttl_seconds, artifact))
    del _SEM_CACHE[:-200]  # bounded


def clear_semantic_cache() -> None:
    _SEM_CACHE.clear()


# ---- the loop ---------------------------------------------------------------------
def _answer_sync(text: str, context_id: str) -> DelegationResult:
    s = get_settings()
    r = _get_retriever()
    qvec = r.query_vector(text)
    cached = _sem_get(qvec)
    if cached is not None:
        return DelegationResult(agent="knowledge", state="completed", text=cached["answer"],
                                artifact={**cached, "cached": True})

    query = text
    hits = r.search(query, k=s.rag_candidates, qvec=qvec)
    graded = _grade(text, hits, context_id)
    rewritten = None
    if not graded:
        rewritten = _rewrite(text, context_id)
        hits = r.search(rewritten, k=s.rag_candidates)
        graded = _grade(text, hits, context_id)
    if not graded:
        art = {"answer": ABSTAIN_TEXT, "sources": [], "abstained": True,
               "rewritten_query": rewritten}
        return DelegationResult(agent="knowledge", state="completed", text=ABSTAIN_TEXT,
                                artifact=art)

    top = graded[: s.rag_top_k]
    context = "\n".join(f"[{h['source']} › {h['section']}] {h['text']}" for h in top)
    sources = sorted({h["source"] for h in top})
    llm = LLMClient(agent="knowledge", session=context_id)
    answer = llm.complete(
        system=("You are a support knowledge agent. Answer ONLY from the provided policy "
                "context. Be concise and cite the section in brackets. If the context "
                "doesn't cover it, say so."),
        messages=[{"role": "user", "text": f"Context:\n{context}\n\nQuestion: {text}"}],
        tier="fast",
    )
    art = {"answer": answer, "sources": sources, "chunks": [h["id"] for h in top],
           "rewritten_query": rewritten}
    _sem_put(qvec, art)
    return DelegationResult(agent="knowledge", state="completed", text=answer, artifact=art)


async def handle(text: str, context_id: str) -> DelegationResult:
    # WHY: retrieval may embed the query (Titan) and grading/answering call Haiku —
    # blocking Bedrock I/O, so the whole loop runs off the event loop.
    return await asyncio.to_thread(_answer_sync, text, context_id)


register_peer("knowledge", handle, _card())
