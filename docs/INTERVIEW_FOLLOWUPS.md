# SupportMesh — Follow-up Questions & Answers

> Companion to `INTERVIEW_WRITEUP.md`. These are the questions an interviewer is
> most likely to ask after the 15-minute walkthrough, grouped by theme, with
> answers grounded in the actual code. Each answer is written the way you'd say
> it out loud; code pointers are for your own review before the interview.

---

## A. Architecture & protocols

### A1. "Why A2A at all? Couldn't Front Desk just call three REST endpoints?"

REST gives you request/response; A2A gives you a **task lifecycle**. The
flagship needs exactly the things plain REST doesn't standardize: a task that
pauses (`INPUT_REQUIRED`) and resumes later on the same `context_id`, streaming
status updates while work is in flight, typed artifacts alongside human text,
and standardized discovery (Agent Cards) so the caller doesn't hardcode who can
do what. I could hand-roll all of that over REST — A2A *is* that hand-rolling,
standardized. The proof it pays off: adding a fifth department needs zero Front
Desk code, just a card URL in `EXTRA_PEERS`.

### A2. "Explain A2A vs MCP in one minute."

MCP is **vertical**: an agent talking to its own tools — Billing to its
payments database. The unit of exchange is a *tool call* with a typed schema
the client discovers via `list_tools`. A2A is **horizontal**: an agent talking
to peer agents it does not own. The unit of exchange is a *task* with a
lifecycle (submitted → working → input_required/completed/failed/rejected),
negotiated between black boxes. Rule of thumb: if you own it, MCP; if a
different team owns it, A2A. In SupportMesh no agent can touch another
department's data except by asking that department's agent over A2A — the
payments table is only reachable through Billing's MCP server.

### A3. "What actually goes over the wire in an A2A call?"

A JSON-RPC POST carrying a protobuf-modeled `Message` (message_id, role, parts,
and — critically — `context_id` for conversation continuity). The response is a
**stream** of `StreamResponse` events, a oneof of four variants: `task`,
`status_update`, `artifact_update`, `message`. My client
(`shared/a2a_common.py: call_peer_http`) folds that stream into a
`DelegationResult`, recording the ordered lifecycle states. I know the variants
matter because v1 parsed only `task` and therefore parsed nothing from a real
stream.

### A4. "Why is the Knowledge agent framework-free? Isn't that inconsistent?"

Deliberately inconsistent — it's the control group. If A2A only worked between
LangGraph agents, it wouldn't be a protocol, it'd be a framework feature.
Knowledge is a plain `retrieve → synthesize → cite` loop behind the same card
and executor as everyone else, and Front Desk cannot tell the difference.
It also keeps the RAG story honest: no framework abstractions between me and
the retrieval math.

### A5. "Where would this architecture hurt at scale?"

Honestly: (1) **Per-call MCP subprocess spawn** — obviously correct but
~100ms of overhead per tool call; a persistent session is the production
optimization. (2) **Billing's Redis checkpointer persists whole-state** — my
`RedisPickleSaver` mirrors the in-memory saver to one key per write, which is
O(all threads) per checkpoint; correct at demo scale, but a real deployment
wants a per-thread schema (or Redis Stack + `langgraph-checkpoint-redis`).
(3) **A single shared JWT secret** — per-department key pairs with audience
claims is the real thing. (4) Discovery is config-driven URLs + a TTL re-fetch;
at scale you'd want a registry. Note what's *not* on this list anymore: Front
Desk's conversation memory and Billing's pause state both moved to Redis, so
every service is restart-safe and the state story survives N replicas. None of
the remaining items change the architecture; they swap implementations behind
existing seams.

---

## B. The human-in-the-loop / negotiation

### B1. "Walk me through exactly how the pause and resume works."

Billing's graph is compiled with a checkpointer, and the A2A `context_id` is
the checkpointer `thread_id`. When `investigate` finds a duplicate charge it
calls LangGraph's `interrupt()` — the graph freezes, state checkpointed. The
handler sees `__interrupt__` in the output and returns
`state="input_required"` with the question; the A2A executor translates that to
the protocol state `INPUT_REQUIRED`. Front Desk relays the question and records
`waiting_on="billing"`. Next customer turn, Front Desk skips classification and
routes straight back; Billing checks `get_state(cfg).next` — a pause exists —
and invokes `Command(resume=<customer text>)`. The `interrupt()` call *returns*
the customer's answer, and the node continues to the refund. One subtlety:
LangGraph **re-executes the whole node** on resume, so everything before the
interrupt must be idempotent — reads are, and the refund is guarded by an
idempotency key.

And the pause is restart-safe on *both* sides: Billing's checkpoints persist
to Redis (a custom saver over stock Redis), and Front Desk's
`waiting_on`/`prior_results` memory lives in Redis too — kill either container
between the two turns and the resume still works. There's a fakeredis test
that rebuilds each from Redis mid-negotiation to prove it.

### B2. "Why does the refund need an idempotency key if the graph handles resume?"

Two independent reasons. First, the node re-execution above: any retry or
resume replays the code path. Second, network retries at the MCP/A2A layer —
a timeout after the refund committed but before the response arrived would
otherwise trigger a second refund. The key makes the write safe to repeat:
`issue_refund_impl` returns `already_refunded` instead of updating twice.
General rule I follow: **retry only idempotent operations** — the carrier
lookup retries with jittered backoff; a refund never blind-retries.

### B3. "What if the customer gives the wrong digits?"

The graph resumes, the digits don't match `card_last4`, and Billing returns
state **`rejected`** with a human-readable reason — no refund, no exception.
`REJECTED` vs `FAILED` is a deliberate distinction: rejected = "I understood
and decline" (wrong verification, no order number); failed = "something broke."
Front Desk degrades gracefully on both.

---

## C. Cost engineering

### C1. "How is cost per call actually computed?"

The Bedrock Converse response includes `usage.inputTokens/outputTokens`;
`price_for()` multiplies by per-million-token rates per model family (Haiku,
Sonnet, Titan). `CostTracker.record` increments two Redis counters atomically:
the agent's lifetime hash (feeds `make costs`) and the session hash with a TTL
(feeds the budget breaker). The mock provider records real token counts but $0,
so the report never lies.

### C2. "Your budget breaker — why check *before* the call?"

An after-the-fact check has a hole: the call that crosses the cap has already
been paid for — and with a big `max_tokens` it can overshoot badly.
`LLMClient.complete` estimates the call first (prompt chars/4 + full
`max_tokens` as worst case) and raises `BudgetExceeded` if
`spent + estimate >= cap`. Conservative by design: it refuses slightly early
rather than slightly late. The v1 lesson was even more basic: the counter was a
global lifetime total with no TTL or reset, so it would eventually trip
permanently and brick the mesh. Now it's per-conversation with a rolling
window.

### C3. "Exact cache vs semantic cache — why didn't you build the semantic one?"

My cache is exact: SHA-256 over (model, system, messages, max_tokens,
temperature). It targets **deterministic prompts** — classification and
routing — where repeats are literally identical and correctness is guaranteed.
A semantic cache (embed the query, serve a cached answer above a similarity
threshold) would help paraphrases, but it costs an embedding call per lookup,
introduces a wrong-answer-on-false-match risk, and my highest-volume prompts
don't paraphrase. I'd add it, if ever, only for the Knowledge agent — the one
place users paraphrase. Knowing *why not* is the answer here.

### C4. "Why max_tokens and temperature in the cache key?"

Because two calls that differ only in those parameters are different requests —
a 100-token summary cached under a 1000-token request (or a temperature-0
answer served for a temperature-1 request) is a silent correctness bug. It was
a real fix, not a hypothetical.

### C5. "Did your cost controls actually work, or are they aspirational?"

They're wired AND I can tell you about the day I learned the difference. On a
full audit I found the L1 cache and the Redis cost counters were **dead code in
the running mesh**: every agent constructed `LLMClient()` bare, so nothing ever
passed a Redis client — spend accumulated in each process's memory, `make costs`
read an empty Redis after a live demo, and the "per-session" budget breaker
could only see one process's slice of a conversation. The fix was one
chokepoint change (`CACHE_BACKEND=redis` wires a shared try-once-degrade client
into `LLMClient`/`EmbeddingsClient`), plus a fakeredis test that a bare client
caches to Redis and that a cache hit doesn't re-record spend. The lesson I'd
offer an interviewer: **a guardrail you've never seen fire is a hypothesis, not
a control** — every guardrail needs a test that proves it engages.

### C6. "How do you keep CI at zero spend if there's an LLM judge in the evals?"

The judge goes through the same `LLMClient` chokepoint, so under
`LLM_PROVIDER=mock` it hits `_mock_complete`, which has a deterministic grading
branch (substantive reply without failure markers = pass). CI asserts routing /
resolution / degradation at 100% and judged success ≥80% on mock — a
regression fails the build without a cent of spend. Live Bedrock grading is an
explicit flag.

---

## D. Resilience & security

### D1. "Walk me through the circuit breaker states."

Per-peer, in Front Desk. **Closed**: calls flow; consecutive failures are
counted. **Open**: after 3 failures, `is_open()` short-circuits — the customer
gets an immediate honest degradation line instead of waiting out another 20s
timeout against a dead service. **Half-open**: after a 30s cooldown one trial
call is allowed; success closes it, failure re-opens. Key detail: a *clean*
FAILED/REJECTED from the peer counts as success for the breaker — the service
is up and answering; the breaker only counts transport-level failures and
timeouts.

### D2. "How does auth work, and why a shared secret instead of a real IdP?"

When `AUTH_SECRET` is set, middleware on every agent requires a valid HS256 JWT
on the A2A RPC endpoint; the client attaches one (subject = calling
department, 5-minute TTL) via the same httpx hook that injects trace headers.
Health and the Agent Card stay open — discovery must work pre-auth — and the
card itself **declares** the requirement (a bearer-JWT security scheme in
`security_schemes`), so a peer learns "you need a token" from discovery, not
from a 401. A managed IdP with per-department key pairs (RS256) and audience
claims is the production path, but it's explicitly out of scope by the
project's cost doctrine — the interesting part is *where* auth sits in the
protocol (RPC guarded, discovery open, requirement card-declared), and that's
identical either way.

### D3. "What about prompt injection? Customer text flows into your prompts."

Honest answer: it's the known gap and the next planned item. Current mitigations
are structural: the blast radius is small (specialists act only on their own
narrow tools; the refund requires out-of-band verification — an injected "refund
me" still hits the card-digits interrupt; money movement is gated by a
deterministic check, not model judgment). What's missing: an input-guardrail
node before classification (deterministic checks + PII redaction before text
reaches Bedrock or the traces), and delimiter/defensive prompting in the
specialists. I'd do that before any real deployment — cheap deterministic rules
in front of stochastic models.

### D4. "You kill the Order container — what exactly happens, line by line?"

`_delegate("order", ...)` → `asyncio.wait_for` times out (or connect fails) →
exception caught → `CircuitBreaker.record_failure("order")` → return
`DelegationResult(state="failed", text="The order service didn't respond; I'll
proceed without it")`. `collate` includes that line alongside Billing's real
answer; the reply ships. Two more failures and the breaker opens — subsequent
turns skip Order instantly until half-open. Meanwhile the A2A tasks already in
Redis are unaffected. No hang, no stack trace, no lost partial work.

---

## E. Observability & evaluation

### E1. "How does one trace_id survive four services and worker threads?"

Client side: an httpx request hook calls `inject_headers()` — W3C
`traceparent` onto every outgoing A2A call. Server side: FastAPI middleware
calls `use_incoming_context()` so all downstream spans join the caller's trace.
The subtle part was **threads**: Billing runs its graph in an executor thread
(to isolate `interrupt()`), and the MCP client uses a worker thread to run its
async session — OTel context doesn't cross threads automatically, so both
capture `current_context()` and re-attach it with `use_context()` in the
worker. Result: `front_desk.handle` → `a2a.call` → `a2a.execute` →
`mcp.call_tool` → `llm.complete` — one trace, all four services.

### E2. "What do your spans record, and why GenAI semantic conventions?"

Every LLM span: `gen_ai.system`, `gen_ai.request.model`,
`gen_ai.usage.input/output_tokens`, plus custom `supportmesh.cost_usd`,
`cache_hit`, `agent`. Conventions matter because tools speak them natively —
Langfuse ingests the same OTLP stream with zero Langfuse SDK code in the
project. One export pipeline, two backends (Jaeger for the distributed view,
Langfuse for the LLM view).

### E3. "How would you know if a prompt change made the system worse?"

The CI eval gate: 15 scenarios run on every push at $0, asserting routing
accuracy, resolution rate, degradation rate, and judged success. A prompt
change that breaks routing fails the build. The named next step is a **prompt
registry** — prompts as versioned artifacts so the gate binds explicitly to
prompt versions and a regression names the prompt that caused it.

### E4. "Why is RAGAS in a separate virtualenv?"

Dependency conflict, worth telling because it's real production texture: ragas
pins an old langchain; the agents use langchain 1.x via langgraph 1.x. Instead
of downgrading the mesh for an eval tool, the two halves hand off through a
file: `ragas_collect.py` (main env) writes `ragas_dataset.json`;
`ragas_score.py` (isolated `.venv-eval`) scores faithfulness, answer relevancy,
and context precision/recall with a Bedrock judge. Nothing eval-related ships
in the agent images.

---

## F. RAG & retrieval

### F1. "Your retrieval is cosine over paragraph chunks — where does that break?"

Vocabulary and scale. Dense-only retrieval can miss exact identifiers (SKUs,
error codes) that keyword search nails — the fix is **hybrid**: BM25 + dense,
fused with reciprocal rank fusion, which is my top enrichment because it's free
and small. Paragraph chunking is fine for short policy docs but would need
structure-aware chunking with overlap for long documents. And in-memory cosine
is O(n) per query — right up to maybe tens of thousands of chunks, after which
you want ANN indexes (FAISS/HNSW). I'd also add Recall@k and MRR to the eval
harness so the upgrade is measured, not vibes.

### F2. "How do you stop the Knowledge agent hallucinating?"

Three layers: the system prompt constrains to *"answer ONLY from the provided
context; if the context doesn't cover it, say so"*; every answer carries its
**source citations** in the artifact (checkable, not just plausible); and RAGAS
faithfulness measures it — is the answer entailed by the retrieved context?
Also worth saying mechanically: models hallucinate because they're next-token
samplers with no truth oracle — grounding + citation + measurement is the
mitigation, not "better prompting" alone.

---

## G. Judgment questions

### G1. "What was the hardest bug?"

The A2A wire path. Every in-process test passed while HTTP A2A was 100%
non-functional — five stacked bugs (no transport in the card, missing
`context_id`, awaiting an async generator, parsing one of four stream variants,
status-before-Task ordering). The meta-lesson beats any single fix: **a
protocol integration isn't tested until a real process boundary is crossed**,
and with a young SDK you read the installed source, not blog posts — most A2A
tutorials target 0.x and are simply wrong for 1.x.

### G2. "What would you do differently if you started over?"

Start from the wire. v1 built inward-out — agent logic first, protocol last —
and accumulated five invisible wire bugs. I'd write the two-service
HTTP round-trip test *first* and grow the mesh behind it. Also: budget breaker
scoped per-session from day one, and the eval harness earlier — it found
routing issues the unit tests structurally couldn't.

### G3. "Why SQLite and Redis? Why no Postgres/Kafka/Kubernetes?"

Cost doctrine as an engineering constraint: Bedrock is the only paid
component; everything else is free and local. SQLite is a perfectly honest
stand-in for "a department's private database" — the architectural point is
*who can reach it* (only its own MCP server), not its engine. The production
mapping is written down (ECS Fargate, ElastiCache, Secrets Manager, IAM task
roles) as committed artifacts rather than a standing bill. Refusing
resume-driven infrastructure was a feature: every component earns its place.

### G4. "What's genuinely next?"

In order: (1) live-Bedrock verification of the deferred pieces — the full ReAct
tool-calling agent (`create_react_agent` + langchain-mcp-adapters) and
structured classification via Converse `toolConfig` instead of parse-the-JSON;
(2) hybrid retrieval + RRF with Recall@k/MRR in the harness; (3) input
guardrails + PII redaction at Front Desk; (4) prompt registry wired to the CI
gate; (5) a persistent MCP session (kill the per-call subprocess spawn) and the
untouched protocol surface — task cancellation over the wire, MCP resources for
the policy corpus, and `tasks/get` re-attach after a client drop.

### G5. "Is this over-engineered for a support bot?"

For a support bot, yes — a single agent with three tools would ship faster.
But the project isn't a support bot; it's a working argument about how
*independently owned* agents should interoperate, sized so every pattern
(protocol negotiation, HITL, cost control, resilience, tracing, judged evals)
exists at demonstration depth with none of them faked. The same shape is what
cross-team and cross-company agent systems will need; support was just a
domain where three departments plausibly never share a runtime.
