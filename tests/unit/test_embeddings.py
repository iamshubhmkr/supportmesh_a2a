"""Embeddings chokepoint: mock provider is deterministic/offline ($0); the Bedrock
Titan retriever's cosine plumbing works (exercised with mock vectors here)."""
from shared.embeddings import EmbeddingsClient, _mock_vector, cosine


def test_mock_embeddings_deterministic_and_normalized():
    client = EmbeddingsClient()  # tests run with LLM_PROVIDER=mock
    v1 = client.embed(["return policy window"])[0]
    v2 = client.embed(["return policy window"])[0]
    assert v1 == v2                       # deterministic
    assert len(v1) == 256
    assert abs(cosine(v1, v1) - 1.0) < 1e-6


def test_cosine_ranks_similar_text_higher():
    a = _mock_vector("refund duplicate charge")
    near = _mock_vector("refund duplicate charge please")
    far = _mock_vector("shipping tracking delivery eta")
    assert cosine(a, near) > cosine(a, far)


def test_bedrock_retriever_cosine_plumbing_runs_offline():
    # _BedrockRetriever uses EmbeddingsClient (mock vectors here) + cosine search
    from agents.knowledge.rag import _BedrockRetriever, _load_docs
    from shared.config import get_settings

    retriever = _BedrockRetriever(_load_docs(get_settings().docs_path))
    hits = retriever.search("what is your return policy?", k=3)
    assert hits and all("source" in h and "score" in h for h in hits)
