# SupportMesh — 15-Minute Interview Walkthrough

> A spoken talk track. Time markers are approximate; each section ends with the
> **one sentence to land** if you're running short. Companion docs:
> `EXECUTION_FLOW.md` (hop-by-hop trace) and `INTERVIEW_FOLLOWUPS.md` (Q&A).

---

## [0:00–1:30] The pitch and the thesis

"SupportMesh is a customer-support system built as a **mesh of four autonomous
agent services** — Front Desk, Billing, Order, and Knowledge — each owned by a
different fictional department. They run as separate containers, share no code
beyond a small `shared/` library and **no state at all**, and collaborate purely
over the **A2A protocol**, discovering each other through Agent Cards.

I built it to internalize one distinction that I think most 'multi-agent' demos
blur: **orchestration versus collaboration**. Most multi-agent projects are one
framework, one process, one shared state dict — that's orchestration. Real
organizations don't work like that: Finance and Logistics would never share a
runtime. Collaboration means separate services, no shared memory, protocol-only
contact. That's what this project builds.

The mental model I'd offer up front: **MCP is vertical, A2A is horizontal.**
MCP connects an agent to *its own* tools — Billing to its payments database.
A2A connects an agent to *peers it does not own* — Front Desk to Billing."

> **Land:** "Four services, zero shared state, two protocols: MCP for an agent's
> own tools, A2A between agents."

---

## [1:30–3:00] The cast and one deliberate oddball

"The flagship scenario: a customer writes *'I was charged twice for order #4521
and it still hasn't shipped.'* That single sentence needs three departments.

- **Front Desk** (LangGraph) owns the conversation. It has **no tools of its
  own** — it only classifies, delegates, relays questions, and merges answers.
- **Billing** (LangGraph, checkpointed) investigates charges and issues refunds,
  through its own MCP server over a payments table.
- **Order** (LangGraph) tracks shipments through its own MCP server, with a
  deliberately flaky carrier mock for resilience demos.
- **Knowledge** does RAG over policy docs — and is **deliberately
  framework-free**, a plain boto3 loop. That's an architectural statement:
  A2A doesn't care what's inside an agent. If a card and the protocol are
  spoken, a plain Python loop is a first-class citizen next to LangGraph.

Every agent is its own FastAPI service publishing an Agent Card at
`/.well-known/agent-card.json` — its skills and capability tags."

> **Land:** "Three LangGraph agents and one bare-Python agent, interchangeable
> behind the same protocol — that's the proof the protocol is doing the work."

---

## [3:00–6:00] Walk the flagship flow

"Let me trace the double-charge message end to end.

**Turn one.** The message hits Front Desk. First, **discovery**: Front Desk
fetches each peer's Agent Card and builds a capability catalog — it has *no
hardcoded knowledge* of which department does what. I proved that property with
a test: drop in a fifth 'escalations' agent and it becomes routable with zero
Front Desk code changes. Then **classification**: Haiku, the cheap model, maps
the message to departments — billing and order here.

Then it **fans out in parallel** — `asyncio.gather` over two A2A calls. Each
call is a streaming request, and the stream goes all the way to the browser:
Front Desk forwards each peer's real A2A lifecycle events over an SSE endpoint,
so the Streamlit task board shows `SUBMITTED → WORKING → …` the moment each
event crosses the wire — genuinely live, not replayed after the turn.

**Order** comes back COMPLETED: packed, not yet shipped, with the tracking info
as a structured artifact.

**Billing** is the interesting one. It finds two identical captured charges,
and before touching money it needs the customer to verify the card. Inside
Billing that's a real LangGraph **`interrupt()`** on a checkpointer; on the wire
it surfaces as the A2A state **`INPUT_REQUIRED`**. Those are the same pause —
the A2A `context_id` is the checkpointer's `thread_id`. Front Desk relays the
question, and crucially it does **not** throw away Order's finished answer — it
shows it now and carries it forward.

**Turn two.** The customer replies '4242'. Front Desk remembers Billing is
waiting and routes straight back. Billing's graph **resumes from its
checkpoint**, verifies the digits, and issues the refund through MCP — with an
**idempotency key**, because the graph re-executes the node on resume and a
refund must never happen twice. Then the one deliberate expensive call in the
whole system: **Sonnet merges** the refund and the ETA into a single empathetic
reply, and I attach the conversation's total LLM cost to it —
cost-per-resolution as a first-class metric."

> **Land:** "A human-in-the-loop pause in one service's private graph, expressed
> as a protocol state a peer can relay — that's the flagship trick."

---

## [6:00–8:30] The protocols, one level deeper

"On **A2A**: I pinned `a2a-sdk` 1.1.0, which is protobuf-based and very
different from the 0.x most tutorials cover. The server side is an
`AgentExecutor` driving a task lifecycle through an event queue; the client
consumes a **stream** of status, artifact, and message events. All protocol
touchpoints live in one shared module, so SDK churn touches one file.

Getting the wire path real taught me the most. Five bugs made HTTP A2A
completely non-functional even though every in-process test passed: cards that
declared no transport interface, a `context_id` that was never sent (so
multi-turn resume was impossible), treating an async generator as awaitable,
parsing only one of four stream event variants, and emitting a status update
before enqueuing the Task. My takeaway: **in-process tests can't validate a
protocol** — you have to cross a real process boundary.

On **MCP**: each specialist's tools are a FastMCP server, and the agent talks
to it over genuine stdio — `initialize → list_tools → call_tool`. The
`list_tools` handshake is the learning moment: the agent *discovers* the tool
schema rather than importing a function. Errors map cleanly at the boundary
too: exceptions become `FAILED` tasks with human-readable messages — stack
traces never cross between departments."

> **Land:** "I can describe exactly what bytes-on-the-wire A2A and MCP are,
> because I debugged both — not just imported them."

---

## [8:30–10:30] Cost engineering (the part most demos skip)

"Bedrock is the **only** paid component — everything else is a free local
container — so cost control is enforced in code, not documented:

1. **One chokepoint.** Every LLM call goes through `shared/llm_client.py`;
   every embedding through `shared/embeddings.py`. Raw boto3 anywhere else is
   an architecture violation.
2. **Model routing.** Haiku by default; Sonnet only where the call site
   declares `tier='reasoning'` — exactly one place: the final synthesis.
3. **L1 cache.** Redis, keyed by hash of model + system + messages +
   max_tokens + temperature, with a TTL. Deterministic prompts like
   classification hit it constantly.
4. **A budget breaker that fails *before* spending.** It pre-estimates the
   call's cost and raises if the session would cross the cap — so the crossing
   call can't slip through. It's scoped per conversation with a TTL window; the
   v1 version was a lifetime global counter that would eventually trip forever
   and brick the mesh. Fixing that was a good lesson in stateful guardrails.
5. **A mock provider.** The entire mesh — including the eval harness and its
   LLM judge — runs deterministically at $0, so CI never spends a cent. Real
   Bedrock is an explicit flag.

Embeddings follow the same doctrine: Bedrock Titan instead of local
sentence-transformers, which dropped torch from the images — the Billing image
builds in about 48 seconds.

One honest story I like telling here: on a full audit I discovered the cache
and the Redis counters were **dead code in the running mesh** — no call site
ever passed a Redis client, so each process kept spend in its own memory and
`make costs` read an empty Redis. One chokepoint fix (`CACHE_BACKEND=redis`)
made the cache, the counters, and a genuinely *cross-service* per-conversation
budget real — plus a test that proves the guardrail engages. Lesson: a
guardrail you've never seen fire is a hypothesis, not a control."

> **Land:** "'How do you control spend across a multi-agent system?' has a code
> answer here, not a slide answer."

---

## [10:30–12:30] Resilience and observability

"Failure handling is built around a demo I can run live: **kill the Order
container mid-task**. The delegate call times out, a per-peer **circuit
breaker** counts the failure — after three it opens and Front Desk stops
hammering the dead peer, half-opening after a cooldown. The customer gets a
partial answer with an honest note, never a hang. Retries use exponential
backoff **with jitter**, and only on idempotent operations — the carrier read
retries; a refund never blind-retries, it relies on its idempotency key.
And the mid-negotiation pause is restart-safe end to end — three pieces of
state, all in Redis behind one knob: the **A2A task store**, Front Desk's
**waiting_on/prior_results memory**, and Billing's **interrupt checkpoints**
(a custom saver over stock Redis, because `langgraph-checkpoint-redis` needs
Redis Stack modules). Kill either container between the two turns and the
resume still completes — there's a fakeredis test that proves it. Cross-agent
calls carry a per-department **JWT** — card and health stay open for
discovery, the RPC endpoint requires auth, and the card itself declares the
bearer-JWT scheme so peers learn the requirement from discovery, not a 401.

For observability: **one W3C trace context** is injected on every outgoing A2A
call and extracted by middleware on the other side, so a single Jaeger trace
spans all four services — including across worker threads, which I had to carry
OTel context into manually. Spans follow the GenAI semantic conventions: every
LLM call records model, tokens, cost, and cache-hit; every MCP call records
tool and transport. The same spans export to self-hosted Langfuse via OTLP."

> **Land:** "One trace ID from the customer's sentence to the SQL update, with
> the cost of the conversation attached to the resolved reply."

---

## [12:30–14:30] Evaluation, and how I know it works

"The eval harness runs **15 scenarios** — happy paths, the negotiation,
multi-department, out-of-scope, and two agent-down cases — and reports routing
accuracy, resolution rate, **LLM-judged task success** with a Haiku judge,
graceful-degradation rate, and latency. Under the mock provider the judge is
deterministic, so a **CI gate** asserts the thresholds on every push at zero
spend — a regression in routing or degradation fails the build.

For the Knowledge agent specifically I run **RAGAS** — faithfulness, answer
relevancy, context precision/recall. Fun production detail: ragas pins an old
langchain that conflicts with langgraph 1.x, so it lives in an isolated venv
and the two halves hand off through a JSON dataset file — collect in the main
env, score in the eval env.

Deployment-wise I kept the cost doctrine: no standing cloud environment, but
committed **ECS Fargate task definitions and a least-privilege Bedrock IAM
policy**, with a doc that fixes a common mental-model error — you don't deploy
*to* Bedrock; Bedrock is the model API your containers call through their task
role."

> **Land:** "Every claim in the README is backed by either a test, an eval
> metric, or a committed artifact."

---

## [14:30–15:00] Close

"What I'd want you to take away: this project is small in surface area but
deep in the two protocols that matter for the next generation of agent systems.
I can explain what A2A actually sends over the wire, how a human-in-the-loop
pause maps from a graph interrupt to a protocol state, and how to run a
multi-agent system with bounded cost and real observability. And I know its
honest limits — the ReAct rebuild and structured tool-use classification are
next, and I'd add input guardrails and PII redaction before ever putting real
customers on it."

---

## Cheat sheet (if you only remember five things)

1. **Thesis:** MCP vertical (agent↔own tools), A2A horizontal (agent↔peers);
   collaboration ≠ orchestration.
2. **Flagship:** parallel fan-out → Billing pauses (`interrupt()` ≙
   `INPUT_REQUIRED`) → resume from checkpoint → idempotent refund → Sonnet
   merge → cost attached.
3. **Cost:** one chokepoint, Haiku-default routing, Redis cache, pre-call
   budget breaker, $0 mock CI.
4. **Resilience:** timeout → circuit breaker → graceful degradation; retries
   only on idempotent ops; the whole pause (task store + Front Desk memory +
   Billing checkpoints) survives restarts in Redis.
5. **Proof:** 15-scenario judged eval + RAGAS + CI gate; one Jaeger trace
   across all four services; five real wire bugs found and fixed.
