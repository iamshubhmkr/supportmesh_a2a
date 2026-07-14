# PROJECT BIBLE — SupportMesh
### Agent-to-Agent Collaboration over A2A + MCP · Bedrock Muscle, Local Everything Else

> The "why" document for a **standalone** project. CLAUDE.md tells Claude Code *what* to build; this records *why every piece exists* so any interview follow-up can be answered from first principles. §9 is your pre-interview read.

---

## 1. Problem Statement (30-second pitch)

Customer support is cross-departmental. One complaint — *"charged twice, order not shipped"* — touches Finance systems and Logistics systems owned by different teams with different databases, release cycles, and trust boundaries.

Typical "multi-agent" demos cheat: all agents inside one framework, one process, one shared memory. Real organizations cannot do that — Finance will never let Logistics' code read its payments database, and neither deploys inside the other's runtime.

**SupportMesh models reality:** four autonomous agent services, each owned by a fictional department, discovering each other and collaborating purely through the open A2A protocol, with each agent's private tools reachable only by itself via MCP. The smallest honest version of the architecture enterprises actually need.

---

## 2. First Principles: Orchestration vs. Collaboration

### 2.1 Orchestration (what most "multi-agent" systems are)
A supervisor dispatches sub-agents that read/write **one shared state object** inside **one process** (e.g., LangGraph `Send()` fan-out). Shared memory makes communication free and merging trivial; one team owns everything; failures are in-process exceptions. Correct design *when one team owns the whole workflow* — impossible across ownership boundaries.

### 2.2 Collaboration (SupportMesh)
- **No shared memory.** Agents exchange protocol messages and artifacts over HTTP. Only the *task* is shared, and the task is a protocol object.
- **Discovery, not imports.** Front Desk learns Billing's capabilities by fetching its **Agent Card** (`/.well-known/agent-card.json`) — never by importing code.
- **Opaque internals.** Billing could be LangGraph, a bare boto3 loop, or a human. We prove it: Knowledge Agent is deliberately framework-free.
- **Failure is distributed-systems failure:** timeouts, partial completion, dead peers. Phase 5 exists because of this.

### 2.3 MCP / A2A complementarity (use this exact framing)
> "MCP standardizes the **vertical** axis — an agent reaching *down* into its own tools and data. A2A standardizes the **horizontal** axis — an agent reaching *across* to peers it doesn't own. In SupportMesh every agent uses MCP for its department's tools and A2A toward other departments; an A2A skill on an Agent Card is often *implemented* internally as MCP tool calls."

### 2.4 "Why not just give Front Desk all the MCP tools?" (the inevitable challenge)
1. **Ownership & security:** Finance exposes a *negotiating agent* with policy baked in ("refunds over a threshold require verification"), not raw DB access. A tool is a capability; an agent is capability **plus judgment plus policy**.
2. **Encapsulation of reasoning:** Billing's fraud heuristics and data quirks stay behind its boundary; Front Desk's prompt doesn't bloat with every department's edge cases.
3. **Independent evolution:** Finance redeploys Billing nightly without coordinating with Customer Experience.
4. **Long-running multi-turn work:** A2A tasks natively pause on `INPUT_REQUIRED`, stream progress, and notify — an awkward fit for synchronous tool calls.

---

## 3. A2A Protocol — Working Knowledge (verified against `a2a-sdk==1.1.0`, June 2026)

- **Agent Card:** JSON manifest at a well-known URL — identity, endpoint, auth schemes, and **skills** (named capabilities + descriptions). "An OpenAPI spec for an agent."
- **Task lifecycle (v1.1.0 enum):** `SUBMITTED → WORKING → (INPUT_REQUIRED ⇄ WORKING) → COMPLETED | FAILED | CANCELED`, plus `REJECTED` (server declines, e.g., out-of-scope or failed policy) and `AUTH_REQUIRED` (we exercise this in Phase 5 with dept JWTs).
- **Message vs. Artifact:** messages are intra-task conversation; artifacts are durable outputs (refund confirmation, shipping report).
- **Streaming:** server-sent task-status / artifact-update events; our Streamlit task board is literally an SSE consumer.
- **SDK reality check (important — most tutorials are stale):** v1.x is protobuf-based. Server = implement `AgentExecutor` (`execute`, `cancel`) + `DefaultRequestHandler`, mounted with `add_a2a_routes_to_fastapi`. Client = `ClientFactory`/`ClientConfig`. The 0.x-era `A2AStarletteApplication` no longer exists. *Interview gold: "I built against a young, moving SDK — pinned versions, read source, wrote a thin adapter layer so protocol churn touches one module."*

Mental model: **A2A is to agents what HTTP+OpenAPI was to services** — a boring, interoperable contract that lets heterogeneous implementations cooperate.

---

## 4. Architecture

```mermaid
flowchart TB
    C[Customer · Streamlit UI + task board] --> FD
    subgraph CX [Customer Experience]
        FD[Front Desk Agent\nLangGraph · :8001]
    end
    subgraph FIN [Finance]
        B[Billing Agent\nLangGraph · :8002] --> BMCP[MCP: payments SQLite,\nrefund API mock]
    end
    subgraph LOG [Logistics]
        O[Order Agent\nLangGraph · :8003] --> OMCP[MCP: orders SQLite,\ncarrier mock]
    end
    subgraph DOCS [Documentation]
        K[Knowledge Agent\nplain boto3 · :8004] --> RAG[(Bedrock Titan embeddings\n+ in-memory cosine)]
    end
    FD <-->|A2A tasks + SSE| B
    FD <-->|A2A tasks + SSE| O
    FD <-->|A2A tasks + SSE| K
    BR[AWS Bedrock\nHaiku ⇄ Sonnet routing] -.->|only paid component| FD & B & O & K
    R[(Redis: tasks, L1 cache,\ncost counters, idempotency)] -.-> FD & B & O & K
    J[Jaeger + Langfuse\nself-hosted] -.->|one trace id| FD & B & O & K
```

**Flagship scenario as a story:** customer reports double charge + no shipment → Front Desk classifies (Haiku), fetches cards, delegates **two parallel A2A tasks** → Order streams progress, completes with ETA artifact → Billing finds two charges, policy demands verification → `INPUT_REQUIRED` ("last 4 digits?") relayed to the customer → answer flows back, Billing refunds via MCP with an idempotency key → Front Desk (Sonnet) merges artifacts into one empathetic reply. One trace ID ties every hop in Jaeger; `make costs` shows the run cost cents.

---

## 5. Key Design Decisions (with rejected alternatives)

| Decision | Chosen | Rejected & why |
|---|---|---|
| LLM muscle | AWS Bedrock Converse, Haiku/Sonnet routing behind one client | Direct Anthropic API: Bedrock matches the author's enterprise pattern (IAM, VPC story) and interview audience. Local LLMs: quality floor too low for negotiation logic. |
| Embeddings | Bedrock Titan (`amazon.titan-embed-text-v2`) | Local models: a multi-GB torch download baked into every image; routing all heavy compute (LLM + embeddings) to Bedrock APIs keeps services light — the production-grade stance. Mock provider uses lexical TF-IDF for $0 offline tests. |
| Inter-agent protocol | A2A 1.1.0 | Custom REST: no standard discovery/lifecycle/streaming, zero interview signal. LangGraph-everywhere: that's orchestration — defeats the thesis. |
| Frameworks | LangGraph ×3 + one framework-free | A second framework (CrewAI etc.): thinner adoption; heterogeneity is proven *stronger* by "no framework at all." |
| MCP topology | One MCP server per specialist | One global MCP server: recreates shared-everything; departments must own their tools. |
| Task persistence | Redis | In-memory: tasks must survive restarts for the P5 demo. Postgres: ops weight, no learning delta. |
| Tracing | Jaeger + Langfuse, one trace ID | Either alone: Jaeger can't show prompts/tokens; Langfuse alone can't show cross-service HTTP spans well. |
| Data | SQLite seeds | Real DBs add weight, not learning. |
| UI | Streamlit | React: time sink; protocol mechanics are the product. |

---

## 6. Phase Plan — Learning Goals & Interview Unlocks

**P0 Scaffold.** Repo, compose (Redis/Jaeger/Langfuse healthy), `shared/llm_client.py` — Bedrock Converse wrapper with model routing, Redis L1 cache, per-agent cost counters, budget breaker — fully unit-tested against mocked boto3. Seed SQLite + RAG corpus.
*Unlock:* "my cost-control layer is code, not a slide."

**P1 Knowledge Agent — first A2A server.** Card, `AgentExecutor`, RAG (chunk → embed via Bedrock Titan → in-memory cosine retrieve → Bedrock synthesis with citations; lexical TF-IDF in mock), artifact emission.
*Unlock:* the protocol's server side with zero framework noise; every lifecycle state explainable.

**P2 Front Desk — first A2A client.** Card discovery, capability matching from card contents, task submission, reply synthesis. LangGraph: classify → route → delegate → respond.
*Unlock:* dynamic discovery vs. hard-coded routing — adding a fifth department requires **zero Front Desk changes**. Demo it.

**P3 Billing + Order + MCP.** ReAct-style LangGraph loops whose tools come from each agent's own MCP server; mocks with injectable latency/failures.
*Unlock:* MCP↔A2A complementarity in running code — an A2A skill implemented via MCP calls.

**P4 Negotiation, streaming, parallelism.** `INPUT_REQUIRED` round-trips relayed to a human; SSE feeding the live task board; parallel delegation + partial merge.
*Unlock:* the things synchronous tool-calling cannot do — §2.4 made tangible.

**P5 Hardening.** Dept-signed JWTs (cards declare the scheme; servers answer `AUTH_REQUIRED`/`REJECTED` appropriately); timeouts; retries with backoff+jitter on idempotent ops only (refunds carry idempotency keys); circuit breaker on dead peers; degradation copy ("Logistics is unreachable — here's what I confirmed"); Redis-persisted tasks surviving container kills.
*Unlock:* distributed-systems literacy — the line between demo and senior portfolio.

**P6 Observability.** W3C trace-context propagated through A2A HTTP hops; spans per lifecycle transition, MCP call, Bedrock call; Langfuse prompt/token detail; **cost-per-resolution** as a first-class metric.
*Unlock:* "show me one customer issue across four services" — the FDE party trick.

**P7 Evaluation.** ~15 scenarios: happy paths, negotiation paths, agent-down paths, out-of-scope (expect `REJECTED`). Metrics: task success (Haiku-judged vs expected outcome), routing accuracy, latency, graceful-degradation rate; RAGAS on Knowledge. Cached-replay mode keeps eval iteration free.
*Unlock:* evaluating a *system of agents*, not single responses — rare interview air.

**P8 Polish.** README, diagram, demo GIF, §9 finalized.

---

## 7. Production Path (documented, deliberately not built — say these proactively)

- SQLite → real department DBs behind hardened MCP servers (HTTP transport, OAuth); Redis → managed Redis + Postgres for audit-grade task history.
- Dept JWTs → enterprise IdP (OIDC) + workload identity; mTLS between services.
- Compose → Kubernetes, one namespace per department, NetworkPolicies allowing **only A2A traffic** between namespaces — the org boundary becomes a network boundary.
- Card fetching → an internal agent registry with versioning/deprecation.
- Human-in-the-loop approval on large refunds — the `INPUT_REQUIRED` machinery already exists; point that out.
- Bedrock: provisioned throughput / cross-region inference profiles, guardrails, prompt caching.

---

## 8. Risks & Honest Limitations

- **SDK churn:** a2a-sdk is young (we verified 1.1.0 breaks 0.x patterns). Mitigation: pinned versions + a thin protocol-adapter module. Good war story.
- **A2A adoption is early.** Honest position: "the protocol is new; the *problem* — cross-boundary agent collaboration — is permanent. If A2A loses to a successor, the architecture transfers."
- Mocked externals mean no real-world data mess; acknowledged.
- Four agents is a deliberate floor; the design scales by adding cards, not code.

---

## 9. Interview Narrative (grows one paragraph per completed phase)

**60-second pitch:**
> "My earlier projects went deep on multi-agent *orchestration* — agents inside one runtime. SupportMesh answers the next architectural question: what happens when agents belong to *different teams*? I built a support mesh of four independently deployed agent services — Front Desk, Billing, Order, Knowledge — that discover each other via Agent Cards and collaborate over the A2A protocol, each using MCP for its own department's tools. Bedrock is the only paid component, behind a client that enforces Haiku/Sonnet routing, caching, and a budget breaker; everything else — Redis, Jaeger, Langfuse — runs locally in Docker. The system does parallel delegation, multi-turn `INPUT_REQUIRED` negotiation relayed to the customer, JWT auth between departments, circuit-breaking on dead agents, and one trace ID end-to-end across all four services. I evaluated it as a *system*: task success, routing accuracy, graceful-degradation rate — and cost per resolution."

**Anticipated follow-ups → where answers live:** why not one agent with all tools (§2.4) · MCP vs A2A overlap (§2.3) · task surviving a crash (P5) · cross-service tracing (P6) · adding a fifth department (P2 demo) · what breaks at 100× (§7) · hardest part (write honestly when you know).

*Per-phase "what I can now explain" notes accumulate below:*

**v1 → "make it real" (Iterations 0–7).** I can now explain, from working code:
- **A2A on the wire** — why a card needs a `supported_interfaces` transport entry
  (else the client raises "no compatible transports"), how the JSON-RPC response is a
  *stream* of `StreamResponse` events (status/artifact/task/message), why the server
  must enqueue a `Task` before any status event, and how a peer resumes a multi-turn
  negotiation by carrying the `context_id`.
- **MCP for real** — the stdio handshake (`initialize → list_tools → call_tool`) and
  why it's "vertical" (agent→its own tools) versus A2A "horizontal" (agent→peers).
- **Durable HITL** — a LangGraph `interrupt()` over a checkpointer *is* the same pause
  as A2A `INPUT_REQUIRED`, with the `context_id` doubling as the checkpointer
  `thread_id`; and why a nested interrupting graph must be isolated (run in a worker
  thread) so its interrupt doesn't bubble to the outer graph.
- **One trace** — W3C context injected on the client (httpx hook) and extracted on the
  server (middleware), carried across worker-thread boundaries so even Billing's
  thread-bound spans join the trace; GenAI semantic-convention attributes; Langfuse
  ingesting the same OTel spans (no SDK).
- **Production muscle** — a per-session budget breaker with a TTL + pre-call estimate;
  retries+jitter / a per-peer circuit breaker / graceful degradation; a Redis task
  store so tasks survive restart; per-department shared-secret JWT; and evaluating the
  mesh as a system (routing accuracy, LLM-judged success, degradation rate, latency)
  behind a CI gate. Deployment: ECS Fargate + Cloud Map, with Bedrock reached via the
  task role — Bedrock is the model API the containers call, not a deploy target.

**Hardening pass (July 2026).** I can now explain:
- **Why guardrails must be wired, not just written** — the L1 cache and Redis cost
  counters existed but no call site passed a Redis client, so in compose every agent
  kept spend in its own process memory and `make costs` read an empty Redis. One
  `CACHE_BACKEND=redis` chokepoint fix made the cache, the per-agent counters, and
  the *cross-service* per-session budget breaker real. Lesson: a guardrail you've
  never seen fire is a hypothesis, not a control.
- **Restart-safe pauses, both halves** — the flagship pause lives in two places:
  Front Desk's `waiting_on`/`prior_results` memory and Billing's `interrupt()`
  checkpoint. Both now persist to Redis (a custom `RedisPickleSaver`, because
  `langgraph-checkpoint-redis` needs Redis Stack modules stock redis:7 doesn't have),
  and a fakeredis test rebuilds each from Redis mid-negotiation to prove it.
- **Live streaming end-to-end** — the peer's real A2A `TaskStatusUpdate` stream is
  forwarded through Front Desk's SSE endpoint to the browser, so the task board
  shows `submitted → working → input_required` the moment each event crosses the
  wire; and why blocking boto3 calls must leave the event loop (`asyncio.to_thread`)
  before any of that can stay responsive.
- **Discovery as an ongoing activity** — cards are re-fetched on a TTL (a peer that
  was down at startup becomes routable without a restart), and when auth is on the
  card *declares* the bearer-JWT scheme, so requirements are discovered from the
  card rather than from a 401.

---

## 10. Glossary (Speaking-Playbook ready)

**A2A** ("ay-to-ay") — open agent↔agent interop protocol: cards, tasks, streaming · **Agent Card** — capability manifest at a well-known URL · **Task lifecycle** — submitted/working/input-required/completed/failed/canceled/rejected/auth-required · **Artifact** — durable task output vs conversational messages · **MCP** — Model Context Protocol, agent↔tool standard · **Converse API** — Bedrock's unified chat inference API · **Circuit breaker** — stop calling a failing peer for a cooldown window · **Trace-context propagation** — W3C headers carried across hops so spans join one trace · **Idempotency key** — client-supplied key so a retried refund executes once · **Budget breaker** — pre-call guard that halts LLM spend past a session cap.


---

## 12. Verified SDK facts (a2a-sdk 1.1.0) — read from installed source, not tutorials

> Most A2A tutorials online target the 0.x API and are **wrong** for 1.1.0. These facts were verified by reading the installed package source and confirmed with a live in-process smoke test.

- **1.x is protobuf-based.** The 0.x `A2AStarletteApplication` no longer exists.
- Well-known card path is **`/.well-known/agent-card.json`** (not `agent.json`).
- **Server:** implement `AgentExecutor` with `async execute(context, event_queue)` and `async cancel(...)`. Drive the task with `TaskUpdater(event_queue, task_id, context_id)`: `.start_work()`, `.add_artifact([parts], name=)`, `.complete(msg)`, `.requires_input(msg)`, `.failed()`, `.reject()`, `.cancel()`, `.new_agent_message([parts])`.
- `RequestContext`: `.get_user_input()`, `.task_id`, `.context_id`, `.message`, `.current_task`.
- **Handler:** `DefaultRequestHandler(agent_executor=, task_store=InMemoryTaskStore(), agent_card=)` — `agent_card` is **required** (aliased to the V2 handler).
- **Mounting:** `add_a2a_routes_to_fastapi(app, agent_card_routes=create_agent_card_routes(card), jsonrpc_routes=create_jsonrpc_routes(handler, rpc_url="/"))`.
- **Builders** in `a2a.helpers.proto_helpers`: `new_text_part(text)`, `get_text_parts(parts)`, `get_message_text(msg)`, `new_text_artifact(...)`.
- **Card:** `AgentCard(name=, description=, version=, capabilities=AgentCapabilities(streaming=True), default_input_modes=[...], default_output_modes=[...], skills=[AgentSkill(id=, name=, description=, tags=[...])])`.
- **Client:** `create_client(url_or_card, ClientConfig(streaming=True))` -> `Client`; `await client.send_message(SendMessageRequest(message=Message(role=Role.ROLE_USER, parts=[new_text_part(...)])))` returns an `AsyncIterator[StreamResponse]`.
- Task states (protobuf enum): `TASK_STATE_{SUBMITTED, WORKING, INPUT_REQUIRED, COMPLETED, FAILED, CANCELED, REJECTED, AUTH_REQUIRED}`.

All of the above is encapsulated in `shared/a2a_common.py` so SDK churn touches one file.

---

## 13. What's built & tested vs what needs your environment

**Built and verified offline in this repo (LLM_PROVIDER=mock, A2A_MODE=inproc):**
- All four agents (Front Desk, Billing, Order, Knowledge) with real Agent Cards.
- Front Desk orchestration as a **LangGraph** graph (classify -> delegate in parallel -> collate), discovery from peer cards, multi-turn resume.
- Billing + Order as **LangGraph** state machines, each with its **own FastMCP server** (`find_charges`/`issue_refund` with idempotency; `track_order` with injectable failure).
- Knowledge agent as a deliberately **framework-free** RAG loop (Bedrock Titan embeddings + in-memory cosine; lexical TF-IDF in mock — no local ML deps).
- `shared/llm_client.py`: Bedrock Converse + mock provider, Haiku/Sonnet routing, Redis L1 cache, and a **budget breaker** that raises before any paid call past `MAX_SESSION_USD`.
- `shared/costs.py`: per-agent token/USD counters (Redis-backed, in-memory fallback).
- `shared/telemetry.py`: OpenTelemetry init + W3C trace-context propagation (no-op safe).
- **46 passing tests** (unit + real-HTTP A2A round trips + MCP-stdio + checkpointer/`interrupt()` + resilience + trace/observability + JWT auth) and a **15-scenario eval harness** (`evals/run_e2e.py`) at 100% checks / 87% LLM-judged, gated in CI (`.github/workflows/ci.yml`).
- Real A2A over HTTP verified end-to-end (client→server JSON-RPC), incl. the flagship multi-turn resume; `mcp_mode=stdio` implemented (`shared/mcp_client.py`) and tested.
- Full Docker assets: per-agent Dockerfiles (all lean — no torch), `docker-compose.yml` (4 agents + Redis + Jaeger + Langfuse + Streamlit UI), `Makefile`; a single agent image was built + run over real A2A.

**Needs your machine / credentials to exercise end-to-end:**
- **Live Bedrock**: set `LLM_PROVIDER=bedrock` + AWS creds. (Offline runs use the mock provider, so token/USD figures are zero until you flip this.)
- **Full 4-container `docker compose up`** (`A2A_MODE=http`) with **Jaeger** + **self-hosted Langfuse**: validated piece-wise (lean images build; one agent ran over real A2A), but the whole-mesh `compose up` is yours to run.
- **RAGAS** scores (isolated env — `make eval-env` → `ragas_collect.py` / `ragas_score.py`): judge + embeddings are Bedrock, so real numbers need AWS creds; collect + dataset assembly are verified offline at $0.
- **Live Bedrock** generally: real LLM prose + Titan embeddings + the `make smoke` check all need AWS creds (mock/TF-IDF stand-ins keep everything $0 until then).

**Known caveat:** in `inproc` mode without Redis, each agent's `LLMClient` keeps its own in-memory `CostTracker`, so `make costs` aggregates across agents only when Redis is up (under compose). By design — Redis is the shared ledger.
