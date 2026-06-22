"""Score evals/ragas_dataset.json with RAGAS. Runs in the ISOLATED .venv-eval.

  judge LLM  -> AWS Bedrock via langchain-aws ChatBedrockConverse (needs AWS creds)
  embeddings -> AWS Bedrock Titan via langchain-aws BedrockEmbeddings (no local model)

Build the env once with `make eval-env`, then `make ragas-score`. This script lives
in a separate venv because ragas's langchain pin conflicts with the agents' stack.
"""
from __future__ import annotations

import json
import os
import sys
import types
from pathlib import Path

# ragas imports langchain_community.chat_models.vertexai, a path recent
# langchain-community removed. We never use VertexAI (judge is Bedrock), so shim it
# so `import ragas` succeeds. (Known ragas/langchain-version issue.)
_vshim = types.ModuleType("langchain_community.chat_models.vertexai")
_vshim.ChatVertexAI = object
sys.modules.setdefault("langchain_community.chat_models.vertexai", _vshim)

DATASET_PATH = Path(__file__).parent / "ragas_dataset.json"


def main() -> int:
    if not DATASET_PATH.exists():
        print(f"no dataset at {DATASET_PATH}; run `make ragas-collect` first (main env).")
        return 1
    rows = json.loads(DATASET_PATH.read_text())

    from ragas import EvaluationDataset, SingleTurnSample, evaluate
    from ragas.embeddings import LangchainEmbeddingsWrapper
    from ragas.llms import LangchainLLMWrapper
    from ragas.metrics import answer_relevancy, context_precision, faithfulness

    region = os.getenv("AWS_REGION", "us-east-1")
    model = os.getenv("MODEL_FAST", "us.anthropic.claude-3-5-haiku-20241022-v1:0")
    try:
        from langchain_aws import ChatBedrockConverse
        judge = LangchainLLMWrapper(
            ChatBedrockConverse(model=model, region_name=region, temperature=0))
    except Exception as e:  # noqa: BLE001 - report cleanly; RAGAS needs a judge
        print(f"Bedrock judge unavailable ({e}).")
        print("RAGAS metrics require an LLM judge — set AWS creds and retry.")
        return 2

    from langchain_aws import BedrockEmbeddings
    embeddings = LangchainEmbeddingsWrapper(BedrockEmbeddings(
        model_id=os.getenv("EMBED_MODEL", "amazon.titan-embed-text-v2:0"),
        region_name=region))

    dataset = EvaluationDataset(samples=[
        SingleTurnSample(
            user_input=r["question"],
            response=r["answer"],
            retrieved_contexts=r["contexts"],
            reference=r["ground_truth"],
        )
        for r in rows
    ])

    result = evaluate(
        dataset,
        metrics=[faithfulness, answer_relevancy, context_precision],
        llm=judge,
        embeddings=embeddings,
    )
    print(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
