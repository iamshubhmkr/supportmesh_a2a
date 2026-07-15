# SupportMesh

A multi-department customer-support system built as **true agent-to-agent (A2A)
collaboration** — four independent agents, no shared memory, talking only over
the open [A2A protocol](https://github.com/google/a2a), each using **MCP** for
its own tools.

> This is the companion to two earlier projects that used multi-agent
> *orchestration* (agents inside one runtime, shared state). SupportMesh is the
> *collaboration* counterpart: separate services that discover each other via
> Agent Cards and negotiate across the network.

## The mesh

```
                    ┌─────────────────┐
   customer  ─────► │  Front Desk     │  (LangGraph; orchestrator; NO tools)
                    │  :8001          │
                    └───┬────┬────┬───┘
            A2A (HTTP)  │    │    │   discovers peers via their Agent Cards
              ┌─────────┘    │    └──────────┐
              ▼              ▼               ▼
       ┌────────────┐ ┌────────────┐ ┌──────────────┐
       │  Billing   │ │   Order    │ │  Knowledge   │
       │  :8002     │ │   :8003    │ │  :8004       │
       │ LangGraph  │ │ LangGraph  │ │ plain loop   │  ◄─ framework-free on
       └─────┬──────┘ └─────┬──────┘ │ (RAG)        │     purpose: proves A2A
         MCP │          MCP │        └──────────────┘     is framework-agnostic
             ▼              ▼
       payments DB     orders DB         policy docs (returns/shipping/warranty)
```

Two axes: **A2A** is the horizontal axis (agent ↔ agent). **MCP** is the
vertical axis (agent ↔ its own tools). No agent can reach another department's
data except by asking that department's agent over A2A.

**Flagship scenario:** *"I was charged twice for order #4521 and it still hasn't
shipped."* → Front Desk fans out to Billing **and** Order in parallel; Billing
finds the duplicate charge and **pauses to verify the card's last 4 digits**
(A2A `input_required`); the customer replies; Billing refunds; Front Desk
synthesizes one reply.

## Quickstart (offline, zero AWS spend)

```bash
make install     # local dev env: all agents + UI + tests + evals
make seed
make test        # unit tests (mocked boto3, zero spend)
make itest       # integration: in-process AND real-HTTP A2A round trips
make e2e         # 15-scenario metrics harness (routing / judge / degradation / latency)
make demo        # scripted end-to-end conversation in the terminal
make ui          # Streamlit chat + live A2A task board (in-process)
```

Everything above runs with `LLM_PROVIDER=mock`: the deterministic stand-in
provider means the whole suite (and the eval gate) runs in CI with **no
credentials and zero Bedrock spend**. `make itest` boots the specialist agents as
real uvicorn A2A servers and drives them over the genuine JSON-RPC protocol.

## What's built

The mesh is fully wired end-to-end (see [ROADMAP.md](ROADMAP.md) for the
iteration-by-iteration build):

- **A2A over the wire** — real Agent Card transport discovery, streaming task
  lifecycle events, `context_id` carried across hops, parallel fan-out with merge,
  multi-turn `INPUT_REQUIRED` negotiation, and **one trace_id across all services**.
- **MCP for real** — Billing/Order call their tools over the genuine MCP stdio
  protocol (`mcp_mode=stdio`); inproc direct-call stays the $0 test default.
- **Durable agent state** — Billing is a checkpointed LangGraph whose verification
  pause is a real `interrupt()`, with the A2A `context_id` as the checkpointer
  `thread_id`. With `TASK_STORE_BACKEND=redis`, *everything* mid-negotiation
  survives a restart: the A2A task store, Front Desk's waiting_on/prior_results
  memory, and Billing's interrupt checkpoints (a plain-Redis `RedisPickleSaver`).
- **Live task board** — Front Desk exposes `POST /chat/stream` (SSE): each
  delegation's lifecycle events stream to the UI the moment they cross the wire
  (in docker mode these are the peer's real A2A stream events), then the merged
  reply arrives as the final event.
- **Resilience** — jittered retries, a per-peer circuit breaker, timeouts, and
  graceful degradation (a down peer never hangs the reply).
- **Cost & auth** — per-session budget breaker with a pre-call estimate; with
  `CACHE_BACKEND=redis` (compose default) the L1 cache, the per-agent cost
  counters behind `make costs`, and the budget session all live in Redis, so
  spend aggregates *across* services per conversation. Per-department JWT on the
  A2A RPC path, and the Agent Card declares the bearer-JWT scheme when auth is on.
- **Discovery with a TTL** — Agent Cards are re-fetched every
  `DISCOVERY_TTL_SECONDS`, so a peer that was down at startup (or a new
  department in `EXTRA_PEERS`) becomes routable without restarting Front Desk.
- **Observability** — GenAI/MCP spans, cross-thread trace linking, cost-per-resolution,
  Langfuse via OTLP.
- **Evaluated as a system** — 15 scenarios with an LLM judge, gated in CI; plus
  **RAGAS** for Knowledge RAG quality (faithfulness/relevancy/precision) in an
  isolated eval env.

## Full mesh in Docker (real A2A + observability)

```bash
cp .env.example .env        # set LLM_PROVIDER=bedrock + AWS creds for live LLM
docker compose up --build
```

- UI:       http://localhost:8501
- Front Desk card: http://localhost:8001/.well-known/agent-card.json
- Jaeger:   http://localhost:16686   (one trace_id per customer issue, across all 4 agents)
- Langfuse: http://localhost:3000    (LLM spans + cost)

In Docker each agent is its **own container** reached over HTTP A2A
(`A2A_MODE=http`), and the MCP servers run as real stdio processes.

To run the same mesh on **AWS (ECS Fargate + Cloud Map + Bedrock task roles)**
on demand, follow [deploy/RUNBOOK.md](deploy/RUNBOOK.md) — step-by-step
commands, cost box, and teardown. Concepts in [deploy/README.md](deploy/README.md).

## Design doctrine

- **Bedrock is the only paid component** — the LLM **and** embeddings (Titan) both
  go to Bedrock APIs so the services stay light (no torch / local models); Redis,
  Jaeger, and Langfuse are local/free. Cost controls are **code, not
  slides**: `shared/llm_client.py` enforces a per-session budget breaker, an L1
  cache, and Haiku-by-default / Sonnet-only-for-merging routing;
  `shared/costs.py` tracks per-agent token + USD spend.
- **Discovery, not imports.** Front Desk reads peers' Agent Cards (skills +
  tags) to decide who handles what. Add a fifth department and Front Desk needs
  zero code changes.
- **Dual transport.** `inproc`/`http` for A2A and `inproc`/`stdio` for MCP — the
  same handler logic runs single-process for tests and genuinely distributed in
  Docker.

See `PROJECT_BIBLE.md` §12–13 for the verified a2a-sdk 1.1.0 API and an honest
breakdown of what's tested offline vs what needs your AWS/Docker environment.

## Layout

```
shared/        config, llm_client, costs, schemas, telemetry, a2a_common
agents/        front_desk/ billing/ order/ knowledge/  (each: card, agent, main, Dockerfile)
data/          seed.sql, seed_db.py, docs/ (policy corpus)
evals/         scenarios.yaml, run_e2e.py (system harness), ragas_collect.py + ragas_score.py (RAGAS, isolated env)
ui/            app.py (Streamlit)
tests/         unit/ + integration/
.claude/       Claude Code scaffold (rules, commands, subagents)
```
