"""Central configuration. Everything is env-driven (12-factor)."""
from __future__ import annotations

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # protected_namespaces: our MODEL_FAST / MODEL_REASON fields would otherwise
    # trip pydantic's reserved "model_" prefix warning at every service start.
    model_config = SettingsConfigDict(env_file=".env", extra="ignore",
                                      protected_namespaces=("settings_",))

    # --- LLM muscle (the only paid component) ---
    # "mock" runs the whole mesh offline with deterministic responses (CI + local dev).
    # "bedrock" uses AWS Bedrock Converse. Flip via LLM_PROVIDER=bedrock + AWS creds.
    llm_provider: str = Field(default="mock")
    aws_region: str = Field(default="us-east-1")
    model_fast: str = Field(default="us.anthropic.claude-3-5-haiku-20241022-v1:0")
    model_reason: str = Field(default="us.anthropic.claude-sonnet-4-20250514-v1:0")
    # Embeddings are a Bedrock call too (Titan) — no local model download. The mock
    # provider uses a lexical retriever so tests stay $0 and offline.
    embed_model: str = Field(default="amazon.titan-embed-text-v2:0")

    # --- Real-life Bedrock behaviour (throttling, timeouts, fallback) ---
    # botocore retries with adaptive backoff on ThrottlingException before we see it
    bedrock_max_attempts: int = Field(default=4)
    bedrock_connect_timeout_seconds: float = Field(default=5.0)
    bedrock_read_timeout_seconds: float = Field(default=60.0)
    # at most this many in-flight Bedrock calls per model per process (throttle guard)
    llm_max_concurrency: int = Field(default=4)
    # when the reasoning model is throttled/unavailable after retries, degrade to the
    # fast model once instead of failing the customer's turn
    fallback_on_throttle: bool = Field(default=True)
    # soft per-call input budget: older message/tool-result content is truncated
    # (never removed — toolUse/toolResult pairs must stay intact) to fit under it
    max_input_tokens: int = Field(default=12000)
    # Bedrock prompt caching (cachePoint after the system prompt + tool schemas).
    # Opt-in: only Anthropic models support it, and prompts below the model's
    # minimum cacheable length are simply not cached.
    bedrock_prompt_cache: bool = Field(default=False)
    # record real Bedrock responses to REPLAY_DIR (LLM_RECORD=1 during a live run);
    # LLM_PROVIDER=replay serves them back at $0 (falls back to mock on a miss)
    llm_record: bool = Field(default=False)
    replay_dir: str = Field(default="evals/replay")

    # --- Cost guardrails ---
    max_session_usd: float = Field(default=1.00)
    cache_ttl_seconds: int = Field(default=3600)
    # rolling window for the per-session spend counter the budget breaker reads;
    # bounds the counter so it can never accumulate forever and brick the mesh.
    budget_window_seconds: int = Field(default=3600)

    # --- Auth (per-department A2A) ---
    # Shared HS256 secret; when set, cross-agent calls require a signed JWT.
    # Blank (default) = open, so local dev/tests run without auth.
    auth_secret: str = Field(default="")
    # Authorization policy for THIS agent: which callers may invoke which skills,
    # "caller:skill skill,caller2:*". Blank = every authenticated peer may call.
    # The JWT `aud` must equal this agent's department name (set per service).
    allowed_callers: str = Field(default="")

    # --- Resilience ---
    delegate_timeout_seconds: float = Field(default=20.0)
    tool_retry_attempts: int = Field(default=3)
    circuit_fail_threshold: int = Field(default=3)
    circuit_reset_seconds: float = Field(default=30.0)

    # --- Infra (all local/free) ---
    redis_url: str = Field(default="redis://localhost:6379/0")
    # A2A task persistence: "memory" (default; lost on restart) or "redis" (durable).
    # Also gates the other durable state: Front Desk conversation memory and the
    # Billing checkpointer — one knob for "state survives a restart".
    task_store_backend: str = Field(default="memory")
    # LLM-layer Redis wiring: "memory" (default; unit tests stay infra-free) or
    # "redis" — the L1 response cache, the per-agent cost counters (`make costs`)
    # and the shared per-session budget counter all live in REDIS_URL. Compose
    # sets redis; without it each process keeps its own in-memory counters and
    # the budget breaker can only see one process's spend.
    cache_backend: str = Field(default="memory")
    # How long a paused conversation (waiting_on / prior_results) is kept.
    conversation_ttl_seconds: int = Field(default=86400)
    # Front Desk's windowed conversation memory: prior turns are fed to the planner
    # up to this many (estimated) tokens; older turns are folded into a summary.
    memory_token_budget: int = Field(default=1200)
    # Planner: how many plan->delegate rounds per turn (1 = no replanning).
    max_plan_rounds: int = Field(default=2)
    # Billing: refunds at/above this amount also need a Finance OPERATOR's approval
    # (a second interrupt() after the customer's card verification). The flagship
    # refund (2499) stays below it so the demo needs no operator.
    refund_approval_threshold_inr: float = Field(default=5000.0)
    # How long discovered Agent Cards are trusted before re-fetching, so a peer
    # that was down at startup (or a newly added one) becomes routable without a
    # Front Desk restart. 0 = cache forever.
    discovery_ttl_seconds: float = Field(default=30.0)

    # --- Transport modes ---
    # inproc = single-process (tests/dev): peers called via the local registry.
    # http   = real A2A over HTTP between containers (docker compose).
    a2a_mode: str = Field(default="inproc")
    # inproc = call the FastMCP tool registry in-process (same schemas, no transport).
    # stdio  = spawn the MCP server as a subprocess and talk the protocol.
    # http   = the MCP server runs as its OWN service (Streamable HTTP) holding the
    #          only mount of the department DB — the production shape.
    mcp_mode: str = Field(default="inproc")
    billing_mcp_url: str = Field(default="http://billing-mcp:9002/mcp")
    order_mcp_url: str = Field(default="http://order-mcp:9003/mcp")

    # Peer endpoints (used only when a2a_mode=http)
    billing_url: str = Field(default="http://billing:8002")
    order_url: str = Field(default="http://order:8003")
    knowledge_url: str = Field(default="http://knowledge:8004")
    # Extra peers, "name=url,name2=url2" — lets you add a department with NO Front
    # Desk code change (it discovers the card and routes by its tags).
    extra_peers: str = Field(default="")

    def peer_endpoints(self) -> dict[str, str]:
        """department -> base URL for every reachable peer (http mode)."""
        eps = {"billing": self.billing_url, "order": self.order_url,
               "knowledge": self.knowledge_url}
        for item in (p.strip() for p in self.extra_peers.split(",")):
            if "=" in item:
                name, url = item.split("=", 1)
                eps[name.strip()] = url.strip()
        return eps

    # --- Business data ---
    db_path: str = Field(default="data/supportmesh.db")
    docs_path: str = Field(default="data/docs")

    # --- Knowledge RAG ---
    rag_chunk_words: int = Field(default=40)       # words per chunk (sentence-aligned)
    rag_chunk_overlap_words: int = Field(default=12)
    rag_top_k: int = Field(default=3)
    rag_candidates: int = Field(default=8)         # fused candidates before grading
    # persisted Titan vectors: rebuilt only when the corpus or model changes
    rag_index_dir: str = Field(default="data/index")
    # semantic cache: a query whose embedding is this close to a cached one reuses
    # that answer (0 = off). Reuses the retrieval query vector — no extra Titan call.
    semantic_cache_threshold: float = Field(default=0.95)
    semantic_cache_ttl_seconds: int = Field(default=3600)

    # --- Observability (optional; no-ops if endpoints absent) ---
    otel_exporter_otlp_endpoint: str = Field(default="")
    # Langfuse ingests OpenTelemetry GenAI spans directly — when these are set, the
    # llm.complete spans are also exported to Langfuse (no langfuse SDK needed).
    langfuse_host: str = Field(default="")
    langfuse_public_key: str = Field(default="")
    langfuse_secret_key: str = Field(default="")
    service_name: str = Field(default="supportmesh")


@lru_cache
def get_settings() -> Settings:
    return Settings()
