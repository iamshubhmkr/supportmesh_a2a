# Cost Guardrails (Bedrock is the ONLY paid component)
- Every LLM call goes through shared/llm_client.py (complete / complete_with_tools / complete_structured); every embedding through shared/embeddings.py. Raw boto3 bedrock-runtime anywhere else = violation. No langchain-aws chat models: they bypass the chokepoint.
- Model routing: Haiku by default; Sonnet only where the call site passes tier="reasoning" with a justifying comment (today: the final synthesis only).
- Exact L1 cache is opt-in per call site (cacheable=...): cache routing/planning/grading/judge; never cache tool-loop turns or the customer-facing synthesis. Key = hash(model, system, messages, tools, params); respect TTL env.
- Budget breaker: raise BudgetExceeded BEFORE the call when session spend + estimate >= MAX_SESSION_USD (default 1.00). Estimates use the calibrated chars/token ratio.
- Token regulation: fit_to_budget under MAX_INPUT_TOKENS truncates old content, never removes messages (tool pairs must stay intact).
- Real-life Bedrock: adaptive retries + timeouts, per-model concurrency cap, throttle fallback reasoning->fast (flagged), prompt caching only behind BEDROCK_PROMPT_CACHE.
- Per-agent token/cost counters (incl. cache-read tokens) persisted to Redis; make costs must always work.
- Unit tests, the harness and CI run with ZERO Bedrock spend (mock provider, scripted tool policies, fakeredis). LLM_PROVIDER=replay serves recorded real responses at $0; make e2e-live records them.
