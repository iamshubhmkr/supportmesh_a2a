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
make install
make seed
make test        # 13 unit + integration tests, mock LLM
make e2e         # system-level scenario harness -> 9/9
make demo        # scripted end-to-end conversation in the terminal
make ui          # Streamlit chat + live A2A task board (in-process)
```

Everything above runs with `LLM_PROVIDER=mock` and `A2A_MODE=inproc`: the whole
mesh runs in one process with deterministic stand-in responses, so it works in
CI with no credentials.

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

## Design doctrine

- **Bedrock is the only paid component.** Everything else (Redis, ChromaDB,
  embeddings, Jaeger, Langfuse) is local/free. Cost controls are **code, not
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
evals/         scenarios.yaml, run_e2e.py, ragas_knowledge.py
ui/            app.py (Streamlit)
tests/         unit/ + integration/
.claude/       Claude Code scaffold (rules, commands, subagents)
```
