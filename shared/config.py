"""Central configuration. Everything is env-driven (12-factor)."""
from __future__ import annotations

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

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
    # How long discovered Agent Cards are trusted before re-fetching, so a peer
    # that was down at startup (or a newly added one) becomes routable without a
    # Front Desk restart. 0 = cache forever.
    discovery_ttl_seconds: float = Field(default=30.0)

    # --- Transport modes ---
    # inproc = single-process (tests/dev): peers called via the local registry.
    # http   = real A2A over HTTP between containers (docker compose).
    a2a_mode: str = Field(default="inproc")
    # inproc = call MCP tool fns through FastMCP's tool manager in-process.
    # stdio  = spawn the MCP server as a subprocess and talk the protocol.
    mcp_mode: str = Field(default="inproc")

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
