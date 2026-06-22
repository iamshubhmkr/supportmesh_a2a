# Cost Guardrails (Bedrock is the ONLY paid component)
- Every LLM call goes through shared/llm_client.py; every embedding call goes through shared/embeddings.py. Raw boto3 bedrock-runtime calls anywhere else = violation.
- Model routing: Haiku by default; Sonnet only where the call site passes tier="reasoning" with a justifying comment.
- Redis L1 cache for deterministic prompts (classification/routing); key = hash(model, system, messages); respect TTL env.
- Budget breaker: raise BudgetExceededError BEFORE the call when session spend > MAX_SESSION_USD (default 1.00).
- Per-agent token/cost counters persisted to Redis; make costs must always work.
- Unit tests and cached-replay evals must run with ZERO Bedrock spend (mock boto3 / replay fixtures).
- Embeddings use Bedrock Titan (amazon.titan-embed-text-v2) via shared/embeddings.py — keep services light, no local model downloads. The mock provider uses a lexical retriever so tests stay ZERO-spend and offline.
