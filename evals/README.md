# Evaluation

Two kinds of evaluation:

## 1. System-level harness (`run_e2e.py`) — runs in the main env, $0

15 end-to-end scenarios scored for routing accuracy, resolution rate, LLM-judged
task success (mock judge in CI, Bedrock when live), graceful-degradation rate, and
latency. Gated in CI by `tests/integration/test_eval_gate.py`.

```bash
make e2e     # or: make demo  (prints each scenario's final reply)
```

## 2. RAGAS — RAG quality of the Knowledge agent (isolated env)

RAGAS scores faithfulness / answer-relevancy / context-precision using an LLM judge.
**It runs in a separate venv** (`.venv-eval`) because ragas pins an older langchain
that conflicts with the agents' **langchain 1.x** stack (pulled in by langgraph 1.x).
The two environments never mix — they hand off through a JSON file:

```
 main env (langchain 1.x)            .venv-eval (ragas' langchain)
 ┌───────────────────────┐  json    ┌───────────────────────────┐
 │ ragas_collect.py      │ ───────► │ ragas_score.py            │
 │ Knowledge agent → rows│ dataset  │ ragas.evaluate(...)       │
 └───────────────────────┘          │  judge+embeds=Bedrock  │
                                     └───────────────────────────┘
```

```bash
make eval-env        # one-time: create .venv-eval from requirements-eval.txt (light — no torch)
make ragas-collect   # main env  -> writes evals/ragas_dataset.json  ($0, mock answers ok)
make ragas-score     # .venv-eval -> RAGAS scores   (needs AWS creds: judge + embeddings are Bedrock)
```

Notes:
- **Judge = Bedrock** (langchain-aws `ChatBedrockConverse`); **embeddings = Bedrock
  Titan** (langchain-aws `BedrockEmbeddings`) — no local model download, so the eval
  env is light (no torch).
- `ragas_score.py` shims `langchain_community.chat_models.vertexai` — a path recent
  langchain-community removed but ragas still imports; we never use VertexAI.
- Nothing here is installed in the agent Docker images — it's offline dev/CI tooling.
- Real RAGAS numbers need the judge LLM, so `make ragas-score` requires AWS creds;
  `make ragas-collect` and the dataset build are exercised at $0.
