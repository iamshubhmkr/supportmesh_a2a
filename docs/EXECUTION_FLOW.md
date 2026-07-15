# SupportMesh — Execution Flow, End to End

> This document explains **how a customer message actually moves through the system**:
> which script runs, which function hops to which function, what gets written to
> SQLite, what gets written to Redis, and what the customer finally sees.
> Two worked examples are traced hop-by-hop:
> **Example A** — the flagship *"I was charged twice for order #4521 and it still hasn't shipped"* (two turns, with a human-in-the-loop pause), and
> **Example B** — a simple policy question answered by RAG.

---

## 1. The big picture

Four **independent services**. Front Desk owns the customer; the other three are
specialists. They share **no state and no imports** — only the A2A protocol.
Billing and Order each own a private **MCP server** (the only door to their data).

```
                              ┌──────────────────────┐
                              │   Streamlit UI       │  ui/app.py
                              │   chat + LIVE board  │
                              └──────────┬───────────┘
                                         │ POST /chat  ·  /chat/stream (SSE:
                                         ▼   lifecycle events as they happen)
     ┌───────────────────────────────────────────────────────────────┐
     │  FRONT DESK  :8001   (Customer Experience)                    │
     │  agents/front_desk/  — LangGraph: classify→delegate→collate   │
     │  no tools of its own; discovers peers via Agent Cards         │
     └────┬──────────────────────┬──────────────────────┬────────────┘
          │ A2A (HTTP/JSON-RPC   │ A2A                  │ A2A
          │  + streaming events) │                      │
          ▼                      ▼                      ▼
 ┌─────────────────┐   ┌─────────────────┐   ┌──────────────────────┐
 │ BILLING  :8002  │   │ ORDER    :8003  │   │ KNOWLEDGE  :8004     │
 │ (Finance)       │   │ (Logistics)     │   │ (Documentation)      │
 │ LangGraph +     │   │ LangGraph       │   │ plain boto3 loop —   │
 │ checkpointer +  │   │                 │   │ NO framework         │
 │ interrupt()     │   │                 │   │ RAG: Titan embeddings│
 └───┬─────────────┘   └───┬─────────────┘   │ + in-memory cosine   │
     │ MCP (stdio)         │ MCP (stdio)     └───────┬──────────────┘
     ▼                     ▼                         ▼
 ┌─────────────┐      ┌─────────────┐         ┌──────────────┐
 │ billing MCP │      │ order MCP   │         │ data/docs/   │
 │ server      │      │ server      │         │ *.md corpus  │
 │  payments   │      │  orders     │         └──────────────┘
 │  table      │      │  table      │
 └──────┬──────┘      └──────┬──────┘
        └────────┬───────────┘
                 ▼
        data/supportmesh.db  (SQLite — seeded from data/seed.sql)

  Cross-cutting (every service):
   shared/llm_client.py ──► AWS Bedrock Converse  (Haiku fast / Sonnet reasoning)
   shared/embeddings.py ──► AWS Bedrock Titan     (embeddings)
   Redis ◄── L1 response cache · cost counters · budget sessions · A2A task store
             · Front Desk conversation memory · Billing interrupt checkpoints
   OTel  ──► Jaeger + Langfuse  (one trace_id across all four services)
```

**Two axes (the project's thesis):**

- **MCP is vertical** — an agent talking to *its own* tools (Billing → payments DB).
- **A2A is horizontal** — an agent talking to *peer agents it does not own*
  (Front Desk → Billing/Order/Knowledge).

---

## 2. Cast of scripts (what each file does, at a high level)

### `shared/` — the only code all agents may import

| Script | Key functions | What it does |
|---|---|---|
| `shared/llm_client.py` | `LLMClient.complete` / `.acomplete`, `_cache_key`, `_estimate_usd`, `_default_redis`, `_bedrock_complete`, `_mock_complete`, `session_cost` | **The single chokepoint for every LLM call.** Routes `tier="fast"` → Haiku and `tier="reasoning"` → Sonnet; checks the Redis L1 cache first; runs the **budget breaker** (pre-estimates cost and raises `BudgetExceeded` *before* the call if the session would cross `MAX_SESSION_USD`); records tokens + USD per agent and per session; emits a `llm.complete` OTel span. With `CACHE_BACKEND=redis` (compose default) a bare `LLMClient()` auto-wires a shared Redis client, so the cache + counters + budget span **all** agent processes. `acomplete` runs the blocking call off the event loop (`asyncio.to_thread`) for async handlers. `LLM_PROVIDER=mock` swaps in a deterministic offline stand-in so the whole mesh runs at $0. |
| `shared/embeddings.py` | `EmbeddingsClient.embed`, `cosine`, `_mock_vector` | The embeddings twin of `llm_client` — Bedrock Titan in production, a deterministic hash-vector in mock. Also records embedding token cost. |
| `shared/a2a_common.py` | `build_card`, `make_executor`, `make_app`, `call_peer_http`, `register_peer`/`get_peer`, `_make_task_store` | **All A2A protocol touchpoints in one file** (so SDK churn touches one module). Server side: builds the Agent Card, wraps a plain async handler in an `AgentExecutor` that drives the task lifecycle, and mounts card + JSON-RPC routes + auth/trace middleware onto FastAPI. Client side: `call_peer_http` sends one message and collapses the **stream** of lifecycle events into a `DelegationResult`. Also hosts the in-process registry used in `a2a_mode=inproc` (tests/dev). |
| `shared/mcp_client.py` | `call_tool`, `list_tools`, `_with_session`, `_run`, `_unwrap` | The **real MCP client** (`mcp_mode=stdio`): spawns the department's FastMCP server as a subprocess, does `initialize → list_tools → call_tool` over stdio, unwraps the result, and runs it all on a worker thread (carrying the OTel context) so sync graph nodes can call it. |
| `shared/costs.py` | `CostTracker.record` / `.session_usd` / `.reset_session` / `.report`, `price_for` | Redis-backed (memory fallback) accounting. Two counters: **per-agent lifetime totals** (feeds `make costs`) and **per-session spend with a TTL** (feeds the budget breaker — the TTL makes it a rolling window that can never permanently trip). |
| `shared/resilience.py` | `retry`, `CircuitBreaker` | `retry()` = exponential backoff **with jitter**, for idempotent calls only. `CircuitBreaker` = per-peer closed→open→half-open, so Front Desk stops hammering a dead peer. |
| `shared/task_store.py` | `RedisTaskStore.save/get/list/delete` | Implements the SDK's `TaskStore` over Redis (`a2a:tasks:<task_id>` → serialized protobuf), so A2A tasks **survive a service restart** when `TASK_STORE_BACKEND=redis`. |
| `shared/checkpoint.py` | `RedisPickleSaver`, `durable_checkpointer` | LangGraph checkpointer that survives restarts on **stock Redis** (no Redis Stack modules): keeps `InMemorySaver` semantics and mirrors its state to one Redis key per write. This is what makes Billing's `interrupt()` pause durable. Gated by the same `TASK_STORE_BACKEND=redis` knob. |
| `shared/redis_util.py` | `redis_or_none` | The one place `REDIS_URL` becomes a client-or-None: try once, ping, degrade to the in-memory fallback if unreachable — the mesh never hard-depends on infra. |
| `shared/auth.py` | `make_token`, `verify_token` | HS256 JWT with a shared secret. When `AUTH_SECRET` is set, the A2A RPC endpoint returns 401 without a valid token; health + Agent Card stay open for discovery. |
| `shared/telemetry.py` | `init_tracing`, `span`, `inject_headers`, `use_incoming_context`, `current_context`/`use_context` | OTel setup + W3C trace-context propagation: the client stamps trace headers on outgoing A2A calls, the server middleware extracts them — **one trace_id across all four services**, including across worker threads. |
| `shared/config.py` | `Settings`, `get_settings` | All configuration from env vars (pydantic-settings): provider, model IDs, budget cap, transport modes (`a2a_mode`, `mcp_mode`), peer URLs, timeouts, Redis URL. |
| `shared/schemas.py` | `DelegationResult` | The pydantic payload Front Desk gets back from a specialist: `agent`, `state` (completed / input_required / failed / rejected), `text`, optional `artifact`, and the ordered lifecycle `events` seen over the wire. |

### `agents/` — the four services

| Script | Key functions | What it does |
|---|---|---|
| `agents/front_desk/agent.py` | `handle_customer` → `_handle_customer`, graph nodes `classify` / `delegate` / `collate`, `_delegate`, `_synthesize`, `_ConversationMemory`, `subscribe_events`/`_emit_event`, `handle` | The orchestrator. Classifies the message against **discovered card tags** (not hardcoded departments), fans out to peers **in parallel** (`asyncio.gather`), merges results, relays a paused peer's question to the customer, and remembers who's waiting so the next turn resumes it. That memory (`waiting_on`/`prior_results`) is **Redis-backed** when `TASK_STORE_BACKEND=redis`, so the pause survives a Front Desk restart. Per-context event sinks feed each delegation's lifecycle events to the SSE stream. Spends Sonnet exactly once: the final synthesis. |
| `agents/front_desk/discovery.py` | `peer_index`, `capability_catalog` | Fetches each peer's `/.well-known/agent-card.json` (or reads inproc-registered cards) and builds `{department: capability tags}`. Cards are **re-fetched after `DISCOVERY_TTL_SECONDS`**, so a peer that was down at startup (or a new one in `EXTRA_PEERS`) becomes routable without a restart. Adding a 5th department needs **zero Front Desk code**. |
| `agents/front_desk/main.py` | `/chat`, `/chat/stream` endpoints | FastAPI shell: mounts the A2A app via `make_app` plus the UI routes — `/chat` (one blocking reply) and `/chat/stream` (**SSE**: a `task_update` per delegation lifecycle event as it happens, then `done` with the merged reply); inits tracing. |
| `agents/billing/agent.py` | `handle`, `_run_graph`, nodes `parse_order` / `investigate`, `_detect_duplicate`, `_find_charges`, `_issue_refund` | Checkpointed LangGraph. Reads charges via MCP, detects a duplicate, then **pauses the graph with `interrupt()`** to ask for card verification — that pause *is* the A2A `INPUT_REQUIRED`. The A2A `context_id` is the checkpointer `thread_id`, so the next turn resumes from the checkpoint (`Command(resume=...)`) and issues the refund with an idempotency key. |
| `agents/billing/mcp_server.py` | tools `find_charges`, `issue_refund` (+ `*_impl`) | FastMCP server — the **only** door to the `payments` table. `issue_refund` is idempotent: an already-refunded charge returns the same result instead of refunding twice. |
| `agents/order/agent.py` | `handle`, nodes `parse_order` / `track`, `_track_order` | LangGraph: extracts the order id, looks up shipment status via MCP with `retry()` (idempotent read), and summarizes status/ETA with Haiku. |
| `agents/order/mcp_server.py` | tool `track_order` | FastMCP server over the `orders` table; `ORDER_TOOL_FAIL=1` injects carrier failures for resilience demos. |
| `agents/knowledge/agent.py` | `handle` | **Deliberately framework-free** (plain loop): retrieve top-3 chunks → answer *only from that context* with Haiku → return answer + cited sources as an artifact. Proves A2A doesn't care what's inside an agent. |
| `agents/knowledge/rag.py` | `build_retriever`, `_load_docs`, `_BedrockRetriever.search`, `_TfidfRetriever.search` | Chunks `data/docs/*.md` by paragraph. Production: Titan embeddings + in-memory cosine. Mock/offline: a dependency-free TF-IDF retriever ($0, no downloads). |
| each agent's `card.py` / `main.py` | `card()`, FastAPI app | Thin adapters: declare the Agent Card (skills + tags + JSONRPC endpoint) and mount it with `make_app`. |

### Everything else

| Script | What it does |
|---|---|
| `ui/app.py` | Streamlit chat + live **A2A task board** (which departments were delegated to, each task's lifecycle, who's waiting). Inproc: calls `handle_customer` directly; Docker: consumes Front Desk's `/chat/stream` SSE, rendering each lifecycle event the moment it arrives. |
| `data/seed.sql`, `data/seed_db.py` | Creates + seeds SQLite. Containers seed on start. |
| `evals/run_e2e.py` | 15-scenario harness: routing accuracy, resolution rate, LLM-judged success (Haiku judge), graceful-degradation rate, latency. Deterministic at $0 under mock. |
| `evals/ragas_collect.py` / `ragas_score.py` | RAGAS for Knowledge, split across two envs (ragas pins an old langchain): collect builds `ragas_dataset.json` in the main env; score runs RAGAS in `.venv-eval`. |
| `scripts/costs.py` | `make costs` — per-agent spend report from the Redis counters. |
| `scripts/bedrock_smoke.py` | One live Converse call to prove creds/region/model id and that the cost counter records it. |

---

## 3. What exists before the first message

**SQLite** — `data/seed.sql` → `data/supportmesh.db` (created by `make seed` locally, or by the container entrypoint on start):

```
orders   (order_id, customer, item, status, carrier, tracking, eta)
payments (charge_id, order_id, customer, amount_inr, card_last4, status, created_at)

Seeded flagship: order #4521 'packed' (not shipped), and TWO captured
charges of ₹2499 on card •••• 4242 → chg_1001 and chg_1002 (the duplicate).
```

**RAG index** — on Knowledge's first request, `build_retriever()` loads
`data/docs/*.md` (returns / shipping / warranty policies), splits on blank lines
(paragraph chunks), and embeds every chunk **once** (Titan, or hash-vectors in
mock). Vectors live in memory — the corpus is small, so a list + cosine beats a
vector DB.

**Redis** — empty, and fills up at runtime with exactly six kinds of keys:

| Key pattern | Written by | Meaning |
|---|---|---|
| `llm:<sha256>` | `LLMClient._cache_set` | L1 response cache. Key = hash(model, system, messages, max_tokens, temperature); TTL = `CACHE_TTL_SECONDS`. Wired when `CACHE_BACKEND=redis`. |
| `costs:<agent>` | `CostTracker.record` | Lifetime hash per agent: calls, in_tokens, out_tokens, usd → the `make costs` report. |
| `costs:session:<context_id>` | `CostTracker.record` | Rolling per-conversation spend (TTL) → what the budget breaker reads — aggregated **across services**, since every agent writes to the same key. |
| `a2a:tasks:<task_id>` | `RedisTaskStore.save` | Serialized protobuf A2A Task → tasks survive restart (`TASK_STORE_BACKEND=redis`). |
| `fd:mem:<context_id>` | `_ConversationMemory.set` | Front Desk's pause memory (`waiting_on` + `prior_results`, TTL = `CONVERSATION_TTL_SECONDS`) → the relay survives a Front Desk restart. |
| `billing:checkpoints` | `RedisPickleSaver._dump` | Billing's LangGraph checkpoints (pickled) → the `interrupt()` pause survives a Billing restart. |

---

## 4. Example A — the flagship (two turns, hop by hop)

### Turn 1 · Customer: *"I was charged twice for order #4521 and it still hasn't shipped."*

```
 ui/app.py                POST /chat {text, context_id="ui-ab12cd34"}
     │
     ▼
 front_desk/main.py  chat()
     │
     ▼
 front_desk/agent.py  handle_customer()          ── opens span "front_desk.handle"
     │
     ▼
 _handle_customer()   _MEM.get("ui-ab12cd34") has no waiting_on → fresh turn
     │
     ▼
 _GRAPH.ainvoke(...)   LangGraph:  classify ──► delegate ──► collate
```

**Hop 1 — `classify` (front_desk/agent.py)**

1. `discovery.peer_index()` — first call fetches every configured peer's
   `/.well-known/agent-card.json` over HTTP and caches the index.
2. `discovery.capability_catalog()` → `{"billing": ["refund","charge",...],
   "order": ["shipping","tracking",...], "knowledge": ["policy",...]}` — built
   from **live cards**, not hardcoded.
3. `LLMClient(agent="front_desk", session=context_id).complete(..., tier="fast")`
   — inside `shared/llm_client.py`:
   - `_cache_key(...)` → check Redis `llm:<hash>` → **miss** (first time).
   - Budget breaker: `costs.session_usd("ui-ab12cd34")` = $0, plus
     `_estimate_usd(...)` — under the $1.00 cap → proceed.
   - `_bedrock_complete()` → **Haiku** classifies → `{"departments": ["billing","order"]}`.
   - `costs.record("front_desk", haiku, in, out, session="ui-ab12cd34")` →
     Redis `costs:front_desk` and `costs:session:ui-ab12cd34` increment.
   - `_cache_set()` → the classification is now cached (a retry of the same
     message costs $0).
4. Result: `state["departments"] = ["billing", "order"]`.

**Hop 2 — `delegate` → parallel fan-out**

```
 delegate()  ── asyncio.gather ──┬── _delegate("billing", ...)   } run
                                 └── _delegate("order", ...)     } CONCURRENTLY
```

Each `_delegate` (front_desk/agent.py):
- checks `_BREAKER.is_open(dept)` — circuit closed, proceed;
- `asyncio.wait_for(call_peer_http(url, text, context_id), timeout=20s)`.

**Hop 3 — `call_peer_http` (shared/a2a_common.py) — the A2A wire**

- Builds an httpx client with a request hook that (a) **injects W3C trace
  headers** (`telemetry.inject_headers`) and (b) attaches a **JWT**
  (`auth.make_token`) when `AUTH_SECRET` is set.
- Builds the A2A `Message` and — critically — sets `msg.context_id`, so the
  peer can tie this turn to the same conversation (without it, `INPUT_REQUIRED`
  could never be answered).
- `client.send_message(req)` returns a **stream**; every `status_update` /
  `artifact_update` / `task` / `message` event is parsed, the ordered states are
  recorded (`submitted → working → …`), and an `on_event` callback lets the UI
  task board animate live.

**Hop 4 — inside the Billing container (server side)**

```
 POST /  (JSON-RPC)
   ├─ middleware _require_auth      → verify_token() or 401
   ├─ middleware _propagate_trace   → use_incoming_context(headers)  ← same trace_id!
   ▼
 make_executor(...)._Exec.execute()          shared/a2a_common.py
   ├─ enqueue new Task (SUBMITTED)           ← protocol: Task before status events
   ├─ TaskUpdater.start_work()               → client sees "working"
   ▼
 billing/agent.py  handle(text, context_id)
   │   runs the graph in a worker thread (run_in_executor) so interrupt()
   │   is isolated and the event loop stays free; OTel ctx carried across.
   ▼
 _run_graph() → _GRAPH.invoke({...}, thread_id=context_id)
   │
   ├─ parse_order()   regex → order_id = "4521"
   ▼
 investigate()
   ├─ _find_charges("4521")
   │     mcp_mode=stdio → shared/mcp_client.call_tool(
   │        "agents.billing.mcp_server", "find_charges", {...})
   │        → spawns mcp_server.py subprocess
   │        → MCP handshake: initialize → call_tool
   │        → find_charges_impl(): SELECT ... FROM payments WHERE order_id='4521'
   │        → returns chg_1001 + chg_1002 (both captured, both ₹2499)
   ├─ _detect_duplicate() → chg_1002 (second identical captured amount)
   ▼
   interrupt({"question": "…confirm the last 4 digits of the card…"})
   │     ◄── the graph FREEZES here; state checkpointed under thread_id
   │         (in compose the checkpoint persists to Redis — RedisPickleSaver —
   │          so even a Billing restart keeps the pause)
   ▼
 handle() sees "__interrupt__" → DelegationResult(state="input_required",
                                                  text=<the question>)
   ▼
 executor: TaskUpdater.requires_input(msg)   → task state INPUT_REQUIRED
   ▼  task persisted to Redis (a2a:tasks:<id>) — survives a restart
 stream back to Front Desk: submitted → working → input_required
```

**Hop 5 — inside the Order container (concurrently!)**

```
 execute() → order/agent.py handle()
   ├─ parse_order() → "4521"
   ├─ track():  retry(lambda: _track_order("4521"), attempts=3)   ← jittered backoff
   │     └─ MCP call_tool "track_order" → SELECT ... FROM orders
   │        → {status:"packed", carrier:"BlueDart", eta:null}
   ├─ LLMClient(agent="order").complete(tier="fast")  → Haiku one-liner
   ▼
 COMPLETED + artifact {"order": {...}}       → stream: submitted → working → completed
```

**Hop 6 — `collate` (front_desk/agent.py) — the partial merge**

`results = [billing: input_required, order: completed]`. A peer is waiting, so:

- reply = **Order's answer + Billing's question together** (a completed peer is
  never thrown away because another peer paused — that was a real v1 bug);
- `waiting_on = "billing"`, and Order's result is saved in
  `prior_results` so it can be merged after the resume;
- `_MEM.set("ui-ab12cd34", {"waiting_on": "billing", "prior_results": [order]})`
  — in compose that lands in Redis (`fd:mem:ui-ab12cd34`), so even a Front Desk
  restart between the turns keeps the pause.

**What the customer sees (turn 1):**

> *"Your order #4521 is packed with BlueDart but hasn't shipped yet …*
> *I found a duplicate charge on this order. To process the refund, please
> confirm the last 4 digits of the card used."*

State right now: Billing's graph is **frozen at `interrupt()`** (checkpointed under
`thread_id = context_id`, persisted to Redis), the A2A task sits in
`INPUT_REQUIRED` in Redis, and Front Desk's who's-waiting memory is in Redis too —
all three pieces of the pause survive a restart of any service.

### Turn 2 · Customer: *"4242"*

```
 handle_customer() → _handle_customer()
   │  _MEM says waiting_on="billing" → SKIP the graph, route straight back
   ▼
 _delegate("billing", "4242", "ui-ab12cd34")  →  call_peer_http (same context_id)
   ▼
 billing handle() → _run_graph():
   │  _GRAPH.get_state(cfg).next is non-empty  → a pause exists
   ▼
 _GRAPH.invoke(Command(resume="4242"), thread_id=context_id)
   │  LangGraph re-executes investigate() up to the interrupt — everything
   │  before it is idempotent reads — then interrupt() RETURNS "4242"
   ├─ digits "4242" == dup["card_last4"] ✓
   ├─ _issue_refund("chg_1002")  → MCP call_tool with a fresh idempotency key
   │     issue_refund_impl(): UPDATE payments SET status='refunded'
   │                          WHERE charge_id='chg_1002'          ← THE DB WRITE
   │     (called again? → returns already_refunded, no double refund)
   ├─ Haiku one-sentence refund summary
   ▼
 COMPLETED + artifact {"refund": {...}, "amount_inr": 2499.0}
   ▼
 Front Desk: merged = prior_results(Order's ETA) + billing result
   ▼
 _synthesize(merged, context_id)  ── tier="reasoning" → SONNET
   │     the ONE deliberate Sonnet call: merging independent department
   │     findings into a single empathetic reply is the real reasoning step
   ▼
 handle_customer(): conversation resolved → attach
   cost_usd = session_cost(context_id)     ← cost-per-resolution, from Redis
```

**Final output (turn 2):** one merged reply — *refund of ₹2499 processed on
charge chg_1002 + order #4521 is packed with BlueDart, ETA when handed to the
carrier* — plus `cost_usd` for the whole conversation (cents).

**What changed, durably:**

| Store | Before | After |
|---|---|---|
| SQLite `payments` | chg_1002 `captured` | chg_1002 **`refunded`** |
| Redis `costs:*` | zeros | front_desk (Haiku×1 + Sonnet×1), billing (Haiku×1), order (Haiku×1) + `costs:session:ui-ab12cd34` total |
| Redis `llm:*` | empty | cached classification + summaries (TTL 1h) |
| Redis `a2a:tasks:*` | empty | the Billing + Order tasks' final protobuf state |
| Redis `fd:mem:*` | `{waiting_on: billing, prior_results: [order]}` after turn 1 | cleared pause (`waiting_on: None`) |
| Redis `billing:checkpoints` | frozen-at-interrupt graph state after turn 1 | the completed graph's checkpoints |
| Jaeger | — | **one trace**: `front_desk.handle` → `a2a.call`×2 → `a2a.execute` → `mcp.call_tool` → `llm.complete`×4, across all services and worker threads |

---

## 5. Example B — a policy question (single turn, RAG)

Customer: *"What is your return policy for headphones?"*

```
 UI → /chat → handle_customer → _handle_customer (nothing waiting) → graph
   │
   ├─ classify: card tags match only "knowledge" → ["knowledge"]
   │     (mock mode gets the SAME behavior from _mock_route, which reads the
   │      capability catalog out of the prompt — routing stays card-driven at $0)
   ├─ delegate → _delegate("knowledge") → call_peer_http(:8004)
   ▼
 knowledge/agent.py  handle()                       ← NO framework, plain code
   ├─ _get_retriever()  (first call: build_retriever())
   │     _load_docs():  data/docs/{returns,shipping,warranty}.md
   │                    → paragraph chunks [{id, source, text}, ...]
   │     bedrock: EmbeddingsClient.embed(all chunks)   ← Titan, ONE-time index
   │     mock:    _TfidfRetriever (lexical, $0, offline)
   ├─ retriever.search(question, k=3)
   │     embed the query → cosine() against every chunk vector → top 3
   ├─ await LLMClient(agent="knowledge").acomplete(tier="fast")
   │     (retrieval + LLM both run off the event loop — Knowledge's handler is
   │      async and blocking Bedrock I/O must never stall the A2A server)
   │     system: "Answer ONLY from the provided policy context ...
   │              If the context doesn't cover it, say so."      ← anti-hallucination
   ▼
 DelegationResult(state="completed", text=answer,
                  artifact={"answer": ..., "sources": ["returns.md"]})
   ▼
 collate(): nobody waiting → _synthesize() → final empathetic reply
```

**Final output:** a grounded answer with `sources: ["returns.md"]` cited in the
artifact. Nothing in SQLite changes (RAG is read-only); Redis gains the cached
classification/answer and knowledge's cost counters (Titan query embedding +
one Haiku call).

---

## 6. The same flow when things break (what the guardrails do)

| Failure | Which code catches it | What the customer sees |
|---|---|---|
| Order container is killed mid-task | `_delegate`: `asyncio.wait_for` timeout → `CircuitBreaker.record_failure`; after 3 failures `is_open()` short-circuits future calls until a half-open trial | *"The order service didn't respond; I'll proceed without it"* — merged with whatever Billing/Knowledge returned. Never a hang. |
| Flaky carrier API (`ORDER_TOOL_FAIL=1`) | `order/agent.py track()`: `retry()` ×3 with jittered backoff (safe — it's an idempotent read) | usually nothing (a retry succeeds); else a clean "carrier temporarily unavailable". |
| Specialist code throws | `make_executor.execute()` try/except → task `FAILED` with a human message | a clean apology — **stack traces never cross the A2A boundary**. |
| Conversation gets expensive | `LLMClient.complete`: `session_usd + estimate >= cap` → `BudgetExceeded` **before** the Bedrock call | the crossing call never happens; per-conversation spend is bounded. |
| Wrong verification digits | `investigate()` after resume → state `rejected` | *"Those digits don't match, so I can't process the refund."* No refund issued. |
| Billing restarts mid-negotiation | `RedisPickleSaver` — the interrupt checkpoint is in Redis, not process memory (plus the INPUT_REQUIRED task in `RedisTaskStore`) | the next turn resumes from the checkpoint as if nothing happened. |
| Front Desk restarts mid-negotiation | `_ConversationMemory` — `waiting_on`/`prior_results` are in Redis | the customer's answer still routes back to Billing, and Order's carried result still merges into the final reply. |

---

## 7. One-paragraph summary

A customer message enters through Streamlit → Front Desk's `/chat`. Front Desk
**discovers** its peers from their Agent Cards, has Haiku pick the departments,
and fans out **parallel A2A tasks**. Each specialist is a genuinely separate
service: Billing/Order reach their SQLite tables **only through their own MCP
servers**, Knowledge answers from a Titan-embedded policy corpus with citations.
When Billing needs the customer (card verification before a refund), its
LangGraph `interrupt()` becomes an A2A `INPUT_REQUIRED` that Front Desk relays —
and on the next turn the checkpointed graph **resumes**, refunds idempotently
(one `UPDATE` in SQLite), and Sonnet merges every department's findings into one
reply. Every delegation's lifecycle streams live to the browser over SSE while
this happens. Along the way Redis has collected the response cache, per-agent
and per-conversation cost counters (the budget breaker's input), the durable A2A
tasks, Front Desk's pause memory, and Billing's graph checkpoints — so the whole
negotiation survives a restart of any service — and Jaeger shows the entire
journey as **one trace**.
