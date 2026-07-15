"""Knowledge Agent internals: deliberately framework-free (plain loop).

Proves A2A doesn't care what's inside an agent: retrieve -> synthesize -> cite.
"""
from __future__ import annotations

from shared.a2a_common import register_peer
from shared.llm_client import LLMClient
from shared.schemas import DelegationResult
from agents.knowledge.rag import build_retriever
from agents.knowledge.card import card as _card

_retriever = None


def _get_retriever():
    global _retriever
    if _retriever is None:
        _retriever = build_retriever()
    return _retriever


async def handle(text: str, context_id: str) -> DelegationResult:
    import asyncio

    # WHY: first call builds the index (Titan embeddings over the corpus) and every
    # search may embed the query — blocking Bedrock I/O, so keep it off the loop.
    hits = await asyncio.to_thread(lambda: _get_retriever().search(text, k=3))
    context = "\n".join(f"[{h['source']}] {h['text']}" for h in hits)
    sources = sorted({h["source"] for h in hits})

    llm = LLMClient(agent="knowledge", session=context_id)
    system = (
        "You are a support knowledge agent. Answer ONLY from the provided policy "
        "context. Be concise. If the context doesn't cover it, say so."
    )
    answer = await llm.acomplete(
        system=system,
        messages=[{"role": "user", "text": f"Context:\n{context}\n\nQuestion: {text}"}],
        tier="fast",
    )
    return DelegationResult(
        agent="knowledge", state="completed", text=answer,
        artifact={"answer": answer, "sources": sources},
    )


register_peer("knowledge", handle, _card())
