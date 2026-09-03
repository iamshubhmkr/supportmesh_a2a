"""Single chokepoint for embeddings — the vertical twin of llm_client.

  * provider switch -> "mock" (offline, deterministic, $0) | "bedrock" (Titan)
  * cost tracking   -> Titan embedding tokens recorded per agent/session

INTERVIEW NOTE: heavy lifting (LLM *and* embeddings) goes to Bedrock APIs so the
services stay light — no torch / sentence-transformers / local model downloads.
The mock provider keeps tests $0 and offline; the Knowledge agent additionally uses
a lexical (TF-IDF) retriever in mock mode for good offline retrieval quality.
"""
from __future__ import annotations

import hashlib
import json
import math

from shared.config import get_settings
from shared.costs import GLOBAL_SESSION

_DIM = 256  # mock vector size (Titan returns its own dimensionality)


def _mock_vector(text: str) -> list[float]:
    """Deterministic, dependency-free embedding for offline/$0 use. Hashes tokens
    into a fixed-size bag-of-words vector (good enough to exercise cosine code)."""
    vec = [0.0] * _DIM
    for tok in text.lower().split():
        h = int(hashlib.md5(tok.encode()).hexdigest(), 16)
        vec[h % _DIM] += 1.0
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


class EmbeddingsClient:
    def __init__(self, agent: str = "embeddings", settings=None, session: str | None = None,
                 cost_tracker=None):
        self.agent = agent
        self.s = settings or get_settings()
        self.session = session or GLOBAL_SESSION
        if cost_tracker is not None:
            self.costs = cost_tracker
        else:
            # lazy: avoid import cycle. Same Redis wiring as the LLM chokepoint so
            # Titan embedding spend shows up in `make costs` too.
            from shared.llm_client import _default_redis, _default_tracker
            self.costs = _default_tracker(self.s, _default_redis(self.s))
        self._bedrock = None

    def embed(self, texts: list[str]) -> list[list[float]]:
        if self.s.llm_provider == "mock":
            return [_mock_vector(t) for t in texts]
        return [self._embed_one(t) for t in texts]

    def _embed_one(self, text: str) -> list[float]:
        if self._bedrock is None:
            import boto3  # lazy so offline/mock needs no boto3
            self._bedrock = boto3.client("bedrock-runtime", region_name=self.s.aws_region)
        resp = self._bedrock.invoke_model(
            modelId=self.s.embed_model,
            body=json.dumps({"inputText": text}),
        )
        data = json.loads(resp["body"].read())
        self.costs.record(self.agent, self.s.embed_model,
                          int(data.get("inputTextTokenCount", len(text) // 4)), 0,
                          session=self.session)
        return data["embedding"]


def cosine(a: list[float], b: list[float]) -> float:
    num = sum(x * y for x, y in zip(a, b, strict=False))
    da = math.sqrt(sum(x * x for x in a))
    db = math.sqrt(sum(y * y for y in b))
    return num / (da * db) if da and db else 0.0
