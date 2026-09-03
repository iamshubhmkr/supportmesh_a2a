# CLAUDE.md — SupportMesh
### Multi-Department Support Resolution via A2A + MCP · Standalone Portfolio Project

> Operating manual for Claude Code. Read fully before writing any code. The "why" behind every decision lives in PROJECT_BIBLE.ipynb. This project is **standalone** — it shares battle-tested *patterns* with the author's earlier projects (LLM client abstraction, caching discipline, eval rigor) but has zero code or runtime dependency on them.

---

## 1. Project Identity

**Name:** SupportMesh
**One-liner:** A customer-support mesh of four autonomous agent services, owned by different fictional departments, that discover each other via Agent Cards and collaborate over the A2A protocol — with each agent's private tools exposed to itself via MCP.

**Core thesis (memorize):**
- **MCP is vertical** — agent ↔ its own tools.
- **A2A is horizontal** — agent ↔ peer agents it does not own.
- Multi-agent *orchestration* (one framework, one process, shared state) ≠ multi-agent *collaboration* (separate services, no shared memory, protocol-only contact). SupportMesh exists to build and demonstrate the latter.

**Purpose:** learning + interview portfolio. Clarity beats cleverness. Non-obvious decisions get a `# WHY:` comment; interview-critical sections get `# INTERVIEW NOTE:`.

---

## 2. Cost & Infrastructure Doctrine (non-negotiable)

**The ONLY paid component is the LLM muscle: AWS Bedrock.** Everything else runs locally and free:

| Concern | Implementation | Cost |
|---|---|---|
| LLM inference | **AWS Bedrock** via `boto3` `bedrock-runtime` **Converse API** — Claude Haiku for routing/classification, Claude Sonnet for reasoning/synthesis (model routing like NeuroSQL pattern) | metered — minimize |
| Embeddings | **AWS Bedrock Titan** (`amazon.titan-embed-text-v2`) via `shared/embeddings.py` — keep services light, no local model download | metered (cheap) |
| Vector store | **In-memory cosine** over the small policy corpus (Titan vectors); mock mode uses a lexical TF-IDF retriever | free |
| Cache | **Redis** local container — L1 response cache + task state + idempotency keys | free |
| Business data | **SQLite** seeded files mounted into containers | free |
| Containers | **Docker Compose**, Docker Desktop personal license, public base images | free |
| Tracing | **Jaeger all-in-one** container (OTel) + **Langfuse self-hosted** container (LLM spans) | free |
| UI | **Streamlit** container | free |

**Cost guardrails Claude Code must implement, not just document:**
1. Every Bedrock call goes through `shared/llm_client.py` — never raw boto3 in agent code.
2. The client enforces: model routing (Haiku default, Sonnet only where the call site declares `tier="reasoning"`), per-agent token + cost counters persisted to Redis, a session **budget breaker** (env `MAX_SESSION_USD`, default 1.00) that raises before the call when exceeded.
3. Redis L1 cache on deterministic prompts (classification, routing) with TTL; cache key = hash(model, system, messages).
4. Evals run with `--cached` replay mode by default; live-LLM eval runs are explicit.
5. A `make costs` target prints per-agent spend from Redis counters.

---

## 3. The Use Case

Customer message: *"I was charged twice for order #4521 and it still hasn't shipped."* Three departments that would never share a runtime must collaborate:

| Agent | Dept | Port | Internals | Responsibility |
|---|---|---|---|---|
| **Front Desk** | Customer Experience | 8001 | LangGraph | Owns the conversation; decomposes issues; discovers specialists via Agent Cards; delegates A2A tasks (parallel where independent); relays `INPUT_REQUIRED` questions to the customer; merges artifacts into one reply. |
| **Billing** | Finance | 8002 | LangGraph | Charge investigation, refunds with idempotency keys. Tools via its own MCP server (payments SQLite, refund API mock). |
| **Order** | Logistics | 8003 | LangGraph | Shipment status, ETAs, address changes. Own MCP server (orders SQLite, carrier mock with injectable latency/failure). |
| **Knowledge** | Documentation | 8004 | **Plain `boto3` loop — no framework** | RAG over product docs/policies (Bedrock Titan embeddings + in-memory cosine). Framework-free on purpose: proves A2A doesn't care what's inside an agent. |

Each agent = own FastAPI service + Dockerfile + Agent Card at `/.well-known/agent-card.json` (+ own MCP server for Billing/Order).

---

## 4. Tech Stack (locked; versions pinned at project start)

| Layer | Choice | Verified notes (June 2026) |
|---|---|---|
| Agent protocol | **`a2a-sdk==1.1.0`** (install extra: `a2a-sdk[fastapi]` — verified correct for 1.1.0) | v1.x is **protobuf-based** and differs from older 0.x tutorials. The old `A2AStarletteApplication` is GONE. Use `a2a.server.routes.add_a2a_routes_to_fastapi`, implement `a2a.server.agent_execution.AgentExecutor` (`execute`/`cancel`), handlers via `DefaultRequestHandler`. Client side: `a2a.client.ClientFactory` + `ClientConfig`. Task states: `TASK_STATE_{SUBMITTED, WORKING, INPUT_REQUIRED, COMPLETED, FAILED, CANCELED, REJECTED, AUTH_REQUIRED}`. **When unsure, read the installed package source — never guess from training data or blog posts.** |
| Tool protocol | **`mcp==1.27.2`** (official SDK, FastMCP server class) | `MCP_MODE=inproc` (registry, tests) · `stdio` (subprocess) · `http` (Streamable HTTP; each MCP server is its own container in compose and holds the only mount of its DB). Agents discover tools via `list_tools` and the model chooses them; retries follow the server's annotations. |
| Agent internals | **LangGraph** (3 agents) + plain boto3 (Knowledge) | |
| LLM | **AWS Bedrock Converse API** via `shared/llm_client.py` | Haiku/Sonnet routing per §2. |
| Service shell | **FastAPI** + uvicorn | health + card + A2A routes mounted together. |
| State/cache | **Redis 7** | task persistence, L1 cache, cost counters, idempotency. |
| RAG | **Bedrock Titan embeddings + in-memory cosine** (mock: lexical TF-IDF) — no local ML deps | |
| Tracing | **OpenTelemetry → Jaeger** + **Langfuse (self-hosted)** | one trace ID across all four services. |
| Eval | **RAGAS** (Knowledge) + custom e2e scenario harness | |
| Packaging | **Docker Compose** | `docker compose up` = whole mesh. |

---

## 5. Repository Layout

```
supportmesh/
├── CLAUDE.md  PROJECT_BIBLE.ipynb  ROADMAP.ipynb  README.md
├── docs/                        # the owner's study notebooks 00..09 (plain-language, one per kind); keep in sync via the docs-sync agent
├── .claude/                     # rules/, commands/, agents/, settings.json
├── docker-compose.yml  .env.example  Makefile
├── shared/                      # ONLY shared code — keep tiny
│   ├── llm_client.py            # Bedrock Converse + routing + cache + budget breaker
│   ├── telemetry.py             # OTel init + W3C trace-context propagation helpers
│   ├── costs.py                 # Redis-backed token/cost counters
│   └── schemas.py               # pydantic models for OUR payloads (not protocol models)
├── agents/
│   ├── front_desk/   main.py · agent.py · a2a_client.py · card.py · Dockerfile
│   ├── billing/      main.py · agent.py · card.py · mcp_server/ · Dockerfile
│   ├── order/        (same shape as billing)
│   └── knowledge/    main.py · agent.py (plain boto3) · rag/ · Dockerfile
├── data/             seed.sql · docs/ (RAG corpus)
├── evals/            scenarios.yaml · run_e2e.py · ragas_collect.py · ragas_score.py (isolated)
├── ui/               app.py (Streamlit chat + live A2A task board)
└── tests/            unit/ · integration/ · conftest.py
```

**Hard rule:** agents import from `shared/` only. One agent importing another agent's package = architecture violation. Agents talk via A2A or not at all.

---

## 6. Build Phases (strict order; detail in bible §6)

- **P0 Scaffold** — layout, compose skeleton (Redis/Jaeger/Langfuse up), `shared/` modules with tests, seed data, Makefile. *Exit:* `docker compose up` healthy; `make costs` prints zeros; llm_client unit-tested with mocked boto3.
- **P1 Knowledge Agent (A2A server #1)** — Agent Card, `AgentExecutor`, RAG pipeline, artifacts. *Exit:* card fetchable via curl; SDK client script gets a cited answer artifact.
- **P2 Front Desk (A2A client)** — card discovery, capability matching, delegation, reply synthesis. *Exit:* policy question flows customer → Front Desk → Knowledge → answer.
- **P3 Billing + Order + their MCP servers** — LangGraph ReAct loops over MCP tools; failure-injection flags. *Exit:* refund and where-is-my-order scenarios resolve end-to-end.
- **P4 Negotiation + streaming + parallelism** — `INPUT_REQUIRED` round-trips relayed to customer; SSE task updates feeding the task board; parallel delegation with partial merge. *Exit:* flagship double-charge scenario resolves with visible negotiation.
- **P5 Hardening** — per-dept JWT auth (card-declared), timeouts, retries+jitter (idempotent ops only), circuit breaker, degradation copy, Redis-persisted tasks surviving restarts.
- **P6 Observability** — trace-context through A2A hops; spans for lifecycle transitions, MCP calls, Bedrock calls; Langfuse prompts/tokens; cost-per-resolution metric.
- **P7 Evaluation** — ~15 scenarios (happy, negotiation, agent-down, out-of-scope); metrics: task success (LLM-judged via Haiku), routing accuracy, latency, graceful-degradation rate; RAGAS for Knowledge.
- **P8 Polish** — README + diagram + demo GIF; bible §9 narrative finalized.

**Never start phase N+1 with phase N exit criteria failing.**

---

## 7. Coding Standards

- Python 3.11+, full type hints, pydantic v2, async-first (no blocking calls in A2A handlers).
- Config via env only (`pydantic-settings`); `.env.example` always current; AWS creds via standard chain, never committed.
- structlog JSON logs; every line carries `task_id` + `trace_id` + `agent`.
- Errors crossing the A2A boundary map to protocol states (`FAILED`/`REJECTED`) with human-readable messages — never leaked stack traces.
- Tests per phase: `unit` (mocked boto3 — no Bedrock spend in CI), `integration` (compose infra), `e2e` (explicit, live-LLM).
- Conventional commits per logical step.

---

## 8. Guardrails for Claude Code

1. **Never invent SDK APIs.** a2a-sdk 1.1.0 and mcp 1.27.2 are pinned; read installed source when uncertain. Most online A2A tutorials target 0.x and are wrong for us.
2. **No shared state between agents** — if a design begs for a shared dict/DB across agents, stop: that's the orchestration trap.
3. **No Bedrock call outside `shared/llm_client.py`.** Budget breaker stays on.
4. **Scope discipline:** no Kubernetes, Kafka, Postgres, managed IdP. They're "production path" bible notes only.
5. **Knowledge Agent stays framework-free.**
6. **Mock external reality** (carrier, payment processor) behind MCP tools with latency/failure injection flags for P5 demos.
7. **Every phase ends with:** passing tests, README section update, and one "what I can now explain" paragraph appended to bible §9.

---

## 9. Commands

```bash
make up            # docker compose up --build (full mesh)
make infra         # redis + jaeger + langfuse only
make test          # pytest -m unit (zero LLM spend)
make itest         # pytest -m integration
make e2e           # python evals/run_e2e.py  (live Bedrock — confirms budget first)
make costs         # per-agent spend report from Redis counters
make ui            # streamlit run ui/app.py
```

---

## 10. Definition of Done

One `docker compose up`, then in Streamlit the flagship message produces: (1) parallel Billing+Order delegation visible on the task board, (2) a Billing `INPUT_REQUIRED` pause relayed to the customer and resumed, (3) one merged empathetic reply with refund + ETA artifacts, (4) a single Jaeger trace spanning all four services, (5) eval harness ≥ target success on scenarios.yaml, (6) killing the Order container mid-task → graceful degradation, not a hang, and (7) `make costs` showing the whole demo ran for cents.
