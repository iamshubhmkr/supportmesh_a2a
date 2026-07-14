# SupportMesh — Enhancement Roadmap (v1 → "make it real")

> This is the post-v1 plan. v1 built a strong **architecture** but, in the mode it
> actually runs, the three hardest technologies — **A2A over the wire, MCP, and real
> Bedrock** — are stubbed or bypassed. You can pass every test today and never speak
> the protocols you're trying to learn. This roadmap fixes that, deepening what
> exists rather than adding breadth.
>
> **Primary learning goal (the spine): end-to-end A2A communication.** Everything
> here is ordered to serve that. MCP and LangGraph are included because they make the
> A2A story real and complete, not as separate trophies.
>
> Read alongside `CLAUDE.md` (doctrine) and `PROJECT_BIBLE.md` (the "why"). This
> supersedes the original P5–P8 phase notes where they conflict.

---

## How to read this

Each iteration is a self-contained, shippable chunk with: **Goal · Why it matters ·
Tasks (the pointers) · Exit criteria.** Iterations are dependency-ordered — don't
start N+1 until N's exit criteria pass. Tasks marked `[verify-sdk]` require reading
the installed `a2a-sdk==1.1.0` / `mcp==1.27.2` source (use the `sdk-scout` agent)
**before** writing code — per rule `03-sdk-discipline`, we never invent SDK APIs.

Legend: 🟢 core to the A2A learning goal · 🔧 production hardening · 📊 observability/eval · 📦 deployment

---

## Scope decisions (the jargon I'm consciously keeping, adapting, or dropping)

You said some jargon may not fit — here's my judgment, so we're aligned before we build:

| Term you mentioned | Decision | Reasoning |
|---|---|---|
| **A2A** | ✅ Core, deepened | The whole point. Gets a dedicated iteration. |
| **MCP** | ✅ Build for real | Currently a server nothing connects to. We build the missing client. |
| **LangGraph** | ✅ Deepen (Billing/Order only) | Rebuild as real ReAct + checkpointer + `interrupt()`. **Knowledge stays framework-free** (architecture rule). |
| **LangChain (classic)** | ❌ Drop | LangGraph is the right tool. Classic LCEL chains add nothing here; adding them is box-ticking. We *will* use `langchain-mcp-adapters` to bridge MCP→tools, which is the modern pattern. |
| **Bedrock** | ✅ Run for real (sparingly) | Keep `mock` as the CI default for $0 spend; make real Converse the thing you operate and debug. Bedrock is the **model API**, not a deploy target. |
| **Docker** | ✅ Fix first | Compose exists but is broken (no DB seeding). Unblocks everything. |
| **Deployment** | ⚠️ Documented + IaC artifacts, not a standing cloud env | ECS/Fargate task defs + IAM policy as **artifacts you can run on demand**, not an always-on deployment (cost doctrine: only Bedrock costs money). **No Kubernetes/Kafka** — explicitly out of scope per `CLAUDE.md §8.4`. |
| **Postgres / managed IdP / K8s** | ❌ Drop | Production-path bible notes only. JWT auth we do with a local shared secret, not a managed IdP. |

---

## Iteration 0 — Make the real paths actually run 🟢🔧

> **STATUS: ✅ DONE** (branch `iteration-0`). The HTTP A2A path — completely
> non-functional in v1 — now works end-to-end and is covered by tests. Standing up
> a real dev environment (`a2a-sdk==1.1.0` installs and all imports verify) exposed
> **five** distinct bugs that made the wire path impossible, none catchable by the
> inproc tests:
> 1. Cards declared **no transport** → client raised `no compatible transports found`. Fixed by populating `supported_interfaces` (JSONRPC) from the previously-ignored `url`.
> 2. `context_id` was **never sent** on the outgoing Message → multi-turn resume impossible. Now propagated.
> 3. `await client.send_message(req)` — it's an **async generator**, not awaitable.
> 4. Stream parsing only handled `task`, ignoring `status_update`/`artifact_update` → it parsed nothing from a real stream. Now handles all four `StreamResponse` variants.
> 5. Executor emitted a status update **before enqueuing the Task** → `Agent should enqueue Task before TaskStatusUpdateEvent`. Now enqueues `new_task(...)` first.
>
> Also found & fixed along the way: `pytest -m unit/integration` selected **zero**
> tests (markers defined but never applied); the shared seeded DB leaked refunds
> across tests (now reseeded per test); compose `env_file: .env` was **required** and
> would have failed `make up` (now optional); no `.dockerignore` baked the local DB
> into images. Proven: lean billing image builds in ~48s (no torch), seeds its DB on
> start, and answers a real A2A call from the host. `requirements.txt` extra
> `[fastapi]` is correct for 1.1.0 (CLAUDE.md's `[http-server]` note is stale — fix in P8).
>
> **Remaining for full exit:** run `make smoke` against real AWS creds (script ready,
> no creds in this env), and a full `docker compose up` of all five services.

**Goal:** `docker compose up` brings up a mesh that resolves the flagship scenario over
**real A2A HTTP**, with one **real Bedrock** call proven to work. Nothing past this is
trustworthy until it's done.

**Why it matters:** today the only working mode (mock + inproc) bypasses A2A entirely.
Until the wire path runs once, every later claim is unverified.

**Tasks (pointers):**
1. `git init` + baseline commit (the project isn't even version-controlled; conventional commits are required by the rules). Tag it `v1-baseline` so we can always diff against the starting point.
2. **Seed the DB in containers.** Add a container entrypoint (or compose init step) that runs `seed_db.py` before the agent starts, and mount a volume so it persists. Today `data/*.db` is gitignored and never created → Billing/Order hit `no such table`. *(ref: `agents/billing/mcp_server.py:23`, all Dockerfiles, `docker-compose.yml`)*
3. **Fix multi-turn A2A over the wire.** `call_peer_http` accepts `context_id` but never threads it into the outgoing `Message`, so the server starts a fresh context every call and the Billing verification can't resume. Propagate `contextId`/`taskId` correctly. `[verify-sdk]` *(ref: `shared/a2a_common.py:127-165`)*
4. **Fix the resume-over-HTTP bug.** `call_peer_http` returns `agent=base_url`; Front Desk then uses that URL as a department key → `KeyError` on resume. Return the department name (or map URL→dept). *(ref: `shared/a2a_common.py:165`, `agents/front_desk/agent.py:41-43,122-129`)*
5. **Stop leaking errors across the A2A boundary.** Wrap the handler call in `make_executor.execute` in try/except → map to a clean `FAILED` task with a human-readable message (architecture rule forbids stack-trace leakage). *(ref: `shared/a2a_common.py:69`)*
6. **One real Bedrock smoke test.** A tiny script / `make` target that does a single live Converse call with `LLM_PROVIDER=bedrock` to prove region/creds/model id work and the cost counter records it. Keep `mock` the default everywhere else.
7. **First real A2A integration test.** A test that boots two agents over HTTP and does a genuine client→server round trip (not the in-process registry, not just `/chat`). This is the test that would have caught all of the above.

**Exit:** `docker compose up` healthy; flagship double-charge resolves end-to-end over HTTP; `make costs` shows a real Bedrock call's spend; the new HTTP integration test passes.

---

## Iteration 1 — A2A end-to-end depth 🟢 (the main event)

> **STATUS: ✅ mostly DONE** (branch `iteration-0`). Delivered & tested:
> - **Parallel merge** — a paused peer no longer discards the others; the flagship merges refund + ETA into one reply (DoD #3). Tested inproc + over HTTP.
> - **Card-driven routing** — `classify` builds a capability catalog from discovered cards; delegation endpoints come from config (`EXTRA_PEERS`), not a hardcoded map. A 5th "escalations" agent is routable with **zero Front Desk code** (test proves it).
> - **Real streaming** — `call_peer_http` records the lifecycle event sequence (submitted→working→terminal) and fires an `on_event` callback; the UI board shows each task's lifecycle. Test asserts `working` is observed before the terminal state over the wire.
> - **Trace propagation** — client injects W3C trace headers (httpx hook), server extracts + attaches them (middleware); spans on both sides. Verified end-to-end: the client `a2a.call` and server `a2a.execute` spans share one trace_id across the real HTTP hop.
>
> **Deferred:** structured classification via Bedrock `toolConfig` (#5) needs real
> Bedrock to be meaningful — overlaps Iteration 5; the catalog prompt is ready for it.
> Explicit REJECTED/FAILED-over-the-wire tests (#6) — partial (clean FAILED mapping
> landed in It 0).

**Goal:** Make A2A communication rich, observable, and correct — streaming, trace
continuity, true parallelism with proper merge, and card-driven routing.

**Why it matters:** this is the iteration you're doing the whole project for. After
Iteration 0 the wire *works*; here it becomes something you deeply understand.

**Tasks (pointers):**
1. **Real streaming.** The cards advertise `streaming=True` but the UI does a blocking POST. Stream `TaskStatusUpdate` / artifact-update events from specialists and surface them live on the Streamlit task board (SSE). Watch a task go `SUBMITTED → WORKING → INPUT_REQUIRED/COMPLETED` in real time. `[verify-sdk]`
2. **Trace-context propagation across hops.** Wire the helpers that already exist but are never called: `inject_headers` on the A2A client, `extract_context` on the server, so **one `trace_id` follows a customer issue through all four services**. This is fundamentally an A2A-wire concern (and the payoff for Jaeger). *(ref: `shared/telemetry.py` — defined, zero callers)*
3. **Correct parallel delegation + partial merge.** Today when Billing pauses, `collate` returns *only* Billing's question and silently drops the Order result from the same fan-out; the resume turn never re-merges. Fix so the flagship produces **one merged reply with refund + ETA** (the actual Definition of Done #3). *(ref: `agents/front_desk/agent.py:81-97,122-129`)*
4. **Card-driven routing (make discovery real).** Feed the discovered card **tags** into classification instead of hardcoding `billing, order, knowledge` in the prompt and the `_delegate` URL map. Goal: adding a 5th agent needs **zero** Front Desk code changes — prove it by dropping in a throwaway 5th card. *(ref: `agents/front_desk/agent.py:55-71`, `discovery.py`)*
5. **Robust classification.** Replace "ask Haiku for JSON, then `json.loads`" with Bedrock Converse **`toolConfig`** structured tool-use (free-text JSON parsing will fail often on a real model). `[verify-sdk]`
6. **Clean A2A error semantics.** Exercise `FAILED` / `REJECTED` / `INPUT_REQUIRED` deliberately with human-readable messages, and confirm Front Desk degrades gracefully on each.

**Exit:** flagship resolves over HTTP with a **live streaming** task board; **one Jaeger trace spans all four services**; parallel merge yields refund + ETA in a single reply; adding a dummy 5th card routes to it with no Front Desk edits.

---

## Iteration 2 — MCP for real (the vertical axis) 🟢

> **STATUS: ✅ DONE** (branch `iteration-0`). Built `shared/mcp_client.py`: with
> `MCP_MODE=stdio`, Billing/Order spawn their FastMCP server as a subprocess and
> call tools over the genuine protocol (`initialize → list_tools → call_tool`),
> with a worker-thread bridge so the sync graph nodes can drive the async client.
> `mcp_mode` now actually switches transports (inproc direct-call stays the
> zero-overhead default for CI/dev). Tests prove the discovery handshake
> (`list_tools` → `find_charges`,`issue_refund`), a real `call_tool` round trip,
> and both agents resolving over stdio. Knowledge stays MCP-free (embeds directly),
> per the architecture rule. Per-call spawn is intentional and simple; a persistent
> session is the production optimization (lands with the It-3 ReAct rebuild).

**Goal:** An agent calls its private tools over the **actual MCP protocol**, not via
direct Python function calls.

**Why it matters:** right now MCP is a server nothing connects to; `mcp_mode` is a
config field no code reads. This completes the "MCP vertical / A2A horizontal" thesis
that the whole project is built to demonstrate.

**Tasks (pointers):**
1. **Build the missing MCP client.** Implement `mcp_mode=stdio`: the Billing/Order agent spawns its `mcp_server.py` as a subprocess and talks the protocol — `stdio_client → ClientSession → list_tools() → call_tool()`. `[verify-sdk]` *(ref: `agents/billing/agent.py:41-49` — currently just calls `*_impl` directly)*
2. **Make `mcp_mode` actually switch transports** (inproc direct-call for CI, stdio protocol for the real path) — mirror the dual-transport pattern A2A already uses.
3. **Tool discovery as a first-class step.** Log/inspect the `list_tools()` handshake so you can *see* the schema the agent receives — that's the MCP learning moment.
4. Keep **Knowledge framework- and MCP-free** (it embeds directly — architecture rule). MCP is for Billing/Order only.

**Exit:** Billing fetches charges and issues refunds **over MCP**; the `list_tools` handshake is visible in logs; `mcp_mode=inproc` still works for CI with zero spend.

---

## Iteration 3 — LangGraph depth (agent internals) 🟢

> **STATUS: ✅ core DONE / ReAct deferred** (branch `iteration-0`). Billing is now a
> **checkpointed LangGraph** (MemorySaver) whose verification step is a real
> **`interrupt()`** — the `_MEM`/`awaiting_verification` hand-roll is gone. The A2A
> `context_id` is the checkpointer `thread_id`, so the durable graph state resumes
> across turns: `interrupt()` in the graph and `INPUT_REQUIRED` on the wire are the
> same pause, and the resume turn is `Command(resume=<digits>)`. Subtlety handled:
> in inproc mode Front Desk runs Billing inside its own graph node, so Billing's
> graph is invoked via `run_in_executor` to isolate its interrupt context (and keep
> the event loop free). Tests cover interrupt→resume→refund, wrong-digits→rejected,
> and no-duplicate→completed. MCP-stdio tool access still works through the new graph.
>
> **Deferred (honest): full ReAct with tool-calling (#1).** A real `create_react_agent`
> needs a tool-calling chat model; the mock provider can't emit tool calls, so it's
> only meaningful against live Bedrock (cost) and isn't free-testable. When running
> live: `ChatBedrockConverse` (langchain-aws) + `langchain-mcp-adapters` to load the
> MCP tools as LangChain tools + `create_react_agent`, keeping the deterministic
> checkpointed graph as the $0 default. Front Desk keeps its plain per-context dict
> (it relays a *peer's* pause rather than pausing its own graph); its durability
> upgrade is the Redis task store in It 4.

**Goal:** Replace the hand-rolled Billing flow with a real, durable, resumable agent —
the pattern interviewers actually probe.

**Why it matters:** the current graphs are linear/conditional with a `_MEM` dict doing
human-in-the-loop by hand. LangGraph's `interrupt()` + checkpointer is the textbook
solution and maps one-to-one onto A2A's `INPUT_REQUIRED`.

**Tasks (pointers):**
1. **Billing as a real ReAct agent.** Use `create_react_agent` / `ToolNode`, binding the MCP tools from Iteration 2 via `langchain-mcp-adapters`. The LLM decides when to call `find_charges` / `issue_refund` instead of a hand-written `decide()`. *(ref: `agents/billing/agent.py:75-144`)*
2. **Durable, resumable state.** Replace the `_MEM` dicts with a **Redis-backed checkpointer** (`langgraph-checkpoint-redis`) and use **`interrupt()`** for the verification pause. The verification round-trip becomes: interrupt → A2A `INPUT_REQUIRED` → customer replies → resume from checkpoint. Redis is already in the stack.
3. Apply the same checkpointer pattern to **Front Desk** conversation memory (so resume survives a restart too).
4. **Knowledge stays a plain boto3 loop** — do not refactor it into LangGraph (architecture rule; it exists precisely to prove A2A doesn't care what's inside).

**Exit:** Billing is a checkpointed ReAct agent calling MCP tools; the verification pause is a true `interrupt()` resumed from Redis; killing and restarting Billing mid-negotiation resumes correctly.

---

## Iteration 4 — Resilience & durable state 🔧 (was P5)

> **STATUS: ✅ DONE** (branch `iteration-0`). Done & tested:
> - **Budget breaker fixed** — was a global lifetime counter that never reset (and
>   would eventually permanently trip). Now a per-session counter with a TTL
>   (rolling window), a `reset_session`, and a **pre-call cost estimate** so the
>   crossing call can't slip through. The A2A `context_id` is threaded as the budget
>   session, so spend is bounded per conversation. Per-agent lifetime totals (the
>   `make costs` report) are unchanged.
> - **Resilience** (`shared/resilience.py`): jittered `retry()` (Order retries its
>   idempotent carrier lookup), a per-peer `CircuitBreaker` (Front Desk stops
>   hammering a down peer, half-open after a cooldown), a configurable delegate
>   timeout, and graceful degradation (a down/failed peer is surfaced in the reply,
>   never a hang or leaked stack trace). Tests: retry-then-succeed, sustained
>   failure → clean FAILED, circuit opens, whole conversation degrades.
> - `make costs` now always exits cleanly (verified against a dead Redis).
>
> - **Redis-backed task store** (`shared/task_store.py`): implements the SDK's async
>   `TaskStore` (save/get/list/delete) over Redis, gated by `TASK_STORE_BACKEND=redis`
>   (default `memory`, so tests stay infra-free; compose sets redis). Tasks are
>   serialized protobuf; a fakeredis test proves a task survives a simulated restart.
>
> - **Per-department JWT auth** (`shared/auth.py`): when `AUTH_SECRET` is set, the
>   A2A RPC endpoint requires a valid HS256 JWT (server middleware verifies; the
>   client attaches one via the same httpx hook used for tracing). Health + the
>   public Agent Card stay open for discovery. Default (no secret) runs open, so
>   dev/tests are unaffected. Tests: unauthenticated → 401, health/card open,
>   authenticated call succeeds. No managed IdP (scope rule) — a local shared secret.

**Goal:** The mesh behaves under failure: timeouts, retries, degradation, surviving
restarts, and a budget breaker that actually works.

**Tasks (pointers):**
1. **Redis-backed A2A task store** — replace `InMemoryTaskStore` so tasks survive a restart (Definition of Done; currently false). `[verify-sdk]` *(ref: `shared/a2a_common.py:108-110`)*
2. **Fix the budget breaker.** It's currently a single global lifetime counter with no TTL or reset → it grows forever across demos until it permanently trips and bricks the mesh. Scope it per `context_id` (or per run), add a TTL, add a reset, and ideally pre-estimate cost from `max_tokens` so the crossing call doesn't slip through. *(ref: `shared/costs.py:55,68`; `shared/llm_client.py:58`)*
3. **Timeouts, retries + jitter (idempotent ops only), circuit breaker** for flaky peers/tools. The carrier mock already has `ORDER_TOOL_FAIL` injection — build the resilience around it. *(ref: `agents/order/mcp_server.py:20-23`)*
4. **Graceful degradation copy** — kill the Order container mid-task → customer gets a partial answer, not a hang (Definition of Done #6).
5. **Per-department JWT auth**, declared in the Agent Card, using a local shared secret (no managed IdP). The A2A security story.
6. Make `make costs` resilient when Redis is down (rule: it must always work).

**Exit:** killing Order mid-task degrades gracefully; tasks survive a restart; the budget breaker trips per-session and resets; auth required on cross-agent calls.

---

## Iteration 5 — Observability, complete 📊 (was P6)

> **STATUS: ✅ DONE** (branch `iteration-0`). Trace *propagation* landed in It 1;
> this adds the detail:
> - **Spans** on every LLM call (`llm.complete` with GenAI semantic-convention attrs:
>   `gen_ai.system`, `gen_ai.request.model`, `gen_ai.usage.input/output_tokens`, plus
>   `supportmesh.cost_usd`/`cache_hit`/`agent`) and every MCP call (`mcp.call_tool`
>   with tool/server/transport), plus a `front_desk.handle` root span.
> - **Cross-thread span linking**: Billing runs its graph in a worker thread (the
>   It-3 interrupt isolation) and the MCP client uses worker threads too — the OTel
>   context is now carried across both, so those spans stay in the one trace.
>   Verified: a flagship resume turn is a single trace containing `front_desk.handle`
>   + `llm.complete[billing]` (from Billing's worker thread) + `llm.complete[front_desk]`.
> - **Cost-per-resolution**: Front Desk attaches `cost_usd` (the conversation's total
>   LLM spend, from the per-session counter) to a resolved reply + the span. Required
>   making the in-memory CostTracker a shared singleton so spend aggregates across the
>   many short-lived LLMClient instances in one conversation (also tightens the It-4
>   budget breaker in memory mode). Mock now records $0 (honest `make costs`).
> - **Langfuse**: the GenAI spans export to Langfuse via OTLP (it ingests OTel) — a
>   second exporter when `LANGFUSE_*` is set; no langfuse SDK, no invented APIs.
> - **ChromaDB fallback** to TF-IDF now logs which backend was chosen + why.
> Tests: in-memory span exporter asserts the LLM + MCP spans/attrs; cost-per-resolution present.

**Goal:** You can *watch* the multi-agent flow — half the point of building it.

**Tasks (pointers):**
1. OTel **spans** around every lifecycle transition, MCP call, and Bedrock call, using GenAI semantic conventions. (Trace *propagation* lands in Iteration 1; this adds the span detail.)
2. **Langfuse integration** in the single LLM chokepoint — prompts, tokens, latency per call. Currently `langfuse_host` is a config field with no SDK and no code. *(ref: `shared/config.py:47`)*
3. **Cost-per-resolution** metric (tie the per-agent counters to a completed customer issue).

**Exit:** one Jaeger trace shows the full fan-out with MCP + Bedrock spans; Langfuse shows prompts/tokens; cost-per-resolution prints for the flagship.

---

## Iteration 6 — Evaluation 📊 (was P7)

> **STATUS: ✅ DONE** (branch `iteration-0`). `evals/run_e2e.py` rewritten into a
> metrics harness over **15 scenarios** (negotiation, order/knowledge/billing happy
> paths, multi-department, out-of-scope, and two agent-down degradation cases).
> Reports **routing accuracy, resolution rate, LLM-judged task success (Haiku judge),
> graceful-degradation rate, and latency**. The judge is deterministic under the mock
> provider (a `_mock_complete` grade branch) so it runs at $0; real Bedrock does real
> grading. Scenarios are isolated (per-scenario DB reseed — refunds mutate state —
> plus memory/breaker/checkpointer resets). A **CI gate** (`test_eval_gate.py`) asserts
> 100% checks / routing / resolution / degradation and ≥80% judged on mock, so a
> regression fails the build. Current run: 40/40 checks, routing 100%, resolution 100%,
> judged 13/15 (the two degradation scenarios are correctly judged "not fully resolved").
>
> **RAGAS (real library, isolated env):** ragas pins an old langchain that conflicts
> with the agents' langchain 1.x (via langgraph 1.x), so it lives in its own
> `.venv-eval` (`requirements-eval.txt`, built by `make eval-env`) and the two hand
> off through a JSON file: `ragas_collect.py` (main env → `ragas_dataset.json`) →
> `ragas_score.py` (eval env → `evaluate`). Judge = Bedrock (langchain-aws
> `ChatBedrockConverse`); embeddings = Bedrock Titan (`BedrockEmbeddings`) — no torch.
> `ragas_score.py` shims the `langchain_community.chat_models.vertexai` path ragas
> still imports but recent langchain-community removed (we use Bedrock, not VertexAI).
> Verified: collect builds a well-formed dataset at $0 (test); score imports ragas +
> assembles the dataset and degrades cleanly without a judge. Real scores need
> `make eval-env` + AWS creds. Nothing here ships in the agent Docker images.

**Goal:** Prove the mesh works, with numbers.

**Tasks (pointers):**
1. Expand `scenarios.yaml` from 4 to ~15 (happy paths, negotiation, agent-down, out-of-scope, ambiguous routing).
2. **LLM-judged task success** (Haiku judge) — `run_e2e.py` currently does substring/state checks, not the judged metric the bible promises. *(ref: `evals/run_e2e.py:24-50`)*
3. Wire **RAGAS** with a judge LLM for Knowledge retrieval quality (currently only runs if a judge is configured). *(ref: `evals/ragas_collect.py` + `evals/ragas_score.py`)*
4. Report routing accuracy, latency, graceful-degradation rate. Add a CI gate (mock/replay, $0 spend).

**Exit:** `make e2e` reports task success / routing accuracy / latency over ~15 scenarios; RAGAS scores Knowledge; CI runs it at zero spend.

---

## Iteration 7 — Deployment capstone 📦 (documented + artifacts)

> **STATUS: ✅ DONE** (branch `iteration-0`). Added `deploy/`: a deployment guide
> (`deploy/README.md`) that fixes the mental model (**you don't deploy *to* Bedrock —
> Bedrock is the model API your containers call via the task role**), maps each local
> compose piece to its AWS equivalent (ECS Fargate services, Cloud Map service
> discovery for peer URLs, ElastiCache Redis, Secrets Manager for `AUTH_SECRET`,
> CloudWatch logs), and lists the steps + cost/security notes. Plus committed,
> JSON-validated artifacts: a **least-privilege Bedrock IAM policy** (Converse on just
> the two Claude models + their cross-region inference profiles — noting profiles need
> permission on both the profile and the underlying foundation-model ARNs), the ECS
> task trust policy, and representative **Fargate task definitions** (front-desk client
> with Cloud Map peer URLs; billing specialist with the Bedrock task role + Secrets
> Manager + the seed entrypoint). No Kubernetes; not a standing deployment (cost).

**Goal:** Understand how this runs in the cloud, without paying for an always-on env.

**Tasks (pointers):**
1. **ECS/Fargate task definitions** for the four agents + Redis, as committed artifacts (not a standing deployment). **No Kubernetes** (scope rule).
2. **IAM policy** scoping `bedrock:InvokeModel` / Converse for the agents; secrets via task role, not env files.
3. A short doc clarifying the mental model: **Bedrock = managed model inference your containers call**, the containers themselves are what you "deploy."

**Exit:** task defs + IAM policy committed; a README section explains the deploy path and the Bedrock relationship; optionally runnable on demand.

---

## Iteration 8 — Polish 📦 (was P8)

> **STATUS: ✅ DONE** (branch `iteration-0`). README updated to reflect what's
> actually built (current `make` targets, a "What's built" capabilities snapshot,
> ROADMAP pointer); the stale `a2a-sdk[http-server]` note in CLAUDE.md corrected to
> the verified `[fastapi]`; and PROJECT_BIBLE §9 gained a "what I can now explain"
> note for the v1→real work (A2A wire details, MCP handshake, durable HITL, one trace,
> production muscle). Architecture diagram + flagship already in the README; a demo
> GIF is the one asset that needs a screen recording (left to you).

**Goal:** Portfolio-ready.

**Tasks:** README + architecture diagram + demo GIF; finalize `PROJECT_BIBLE.md §9`
("what I can now explain") for each technology; ensure CLAUDE.md claims match reality
(remove or correct anything still aspirational).

---

## Consolidated improvement backlog (every pointer, mapped to its iteration)

**Correctness / blocking**
- [x] Containers never seed the DB → Billing/Order crash — *It 0 (seed entrypoint)*
- [x] `call_peer_http` drops `context_id` → no multi-turn resume over wire — *It 0*
- [x] Resume bug: `agent=base_url` used as dept key → KeyError — *It 0*
- [x] Handler exceptions leak across A2A boundary (no try/except in executor) — *It 0*
- [x] Cards declared no transport interface → `no compatible transports found` — *It 0*
- [x] `await client.send_message` (async generator) + stream parsed only `task` — *It 0*
- [x] Executor emitted status before enqueuing the Task — *It 0*
- [x] Parallel merge loses the Order result when Billing pauses — *It 1 (done; flagship merges refund + ETA)*
- [x] Redis never wired into LLMClient/EmbeddingsClient → L1 cache dead, `make costs` empty after a compose demo, budget breaker per-process only — *hardening pass: `CACHE_BACKEND=redis` chokepoint wiring*

**Protocols (the learning core)**
- [x] No MCP client exists; `mcp_mode` never read — *It 2: stdio client; agents call tools over the protocol*
- [x] A2A HTTP path untested end-to-end — *It 0: real client→server + flagship test*
- [~] Bedrock never run by default; structured tool-use not used — *It 0: smoke script ready (run w/ creds); tool-use in It 1*

**Agent internals**
- [~] Graphs are hand-rolled; no ReAct / `interrupt()` / checkpointer — *It 3: checkpointer + interrupt() done; ReAct deferred to live Bedrock*
- [x] `_MEM` dicts instead of durable checkpointed state — *It 3: Billing on a checkpointer; hardening pass: FD memory AND Billing checkpoints persist to Redis (TASK_STORE_BACKEND=redis) — both halves of a pause survive a restart (fakeredis-proven)*

**Resilience / state**
- [x] `InMemoryTaskStore` → tasks don't survive restart — *It 4: Redis task store (gated by TASK_STORE_BACKEND), survives restart (fakeredis test)*
- [x] Budget breaker is a global lifetime counter, no TTL/reset — *It 4: per-session + TTL + reset + pre-call estimate*
- [x] No retries / circuit breaker / timeouts beyond a 20s wait — *It 4: retry+jitter, per-peer circuit breaker, configurable timeout, graceful degradation*
- [x] No cross-agent auth — *It 4: shared-secret JWT on the RPC path (gated by AUTH_SECRET)*

**Observability / eval**
- [x] Trace-context helpers defined but never called — *It 1: injected on client, extracted on server, verified same trace_id across the hop*
- [x] Langfuse declared but not integrated — *It 5: GenAI spans exported to Langfuse via OTLP (no SDK)*
- [x] Only 4 eval scenarios; no LLM judge; RAGAS needs a judge — *It 6: 15 scenarios + Haiku judge + metrics + CI gate (RAGAS still needs real Bedrock)*

**Smaller polish**
- [x] Cache key ignores `temperature`/`max_tokens` — *fixed (post-roadmap): key now includes both*
- [x] ChromaDB ephemeral / heavy local embeddings — *post-roadmap: embeddings moved to Bedrock Titan (shared/embeddings.py); dropped chromadb + sentence-transformers/torch; mock uses lexical TF-IDF. Knowledge image is now base-only.*
- [x] No agent healthchecks / readiness gating in compose — *It 0*
- [x] `requirements.txt` extra: `[fastapi]` confirmed correct for 1.1.0 (CLAUDE.md note stale) — *It 0*
- [x] `pytest -m unit/integration` selected zero tests (markers never applied) — *It 0*
- [x] Shared seeded DB leaked refunds across tests (now reseeded per test) — *It 0*
- [x] compose `env_file: .env` was required → `make up` would fail without it — *It 0*
- [x] Blocking boto3 / sync Redis / `graph.invoke` inside async handlers — *hardening pass: `acomplete`/`to_thread` in Knowledge + FD resume; Billing already ran in an executor; sync graph nodes run off-loop under `ainvoke`*
- [x] UI task board was post-hoc — *hardening pass: `POST /chat/stream` SSE forwards the peers' real A2A lifecycle events live; Streamlit consumes it in docker mode*
- [x] Discovery cached cards forever (down-at-startup peer never routable) — *hardening pass: DISCOVERY_TTL_SECONDS re-fetch*
- [x] Card didn't declare the JWT requirement — *hardening pass: bearer-JWT security scheme on the card when AUTH_SECRET is set; JWT `sub` names the actual caller*
- [ ] Duplicate detection keys on amount only — *It 1 (optional)*
- [ ] Persistent MCP session (per-call spawn = handshake per tool call) — *deferred*
- [ ] Cancellation flow + MCP resources/prompts — *nice-to-have protocol surface*

---

## What you'll be able to explain after each iteration (the real deliverable)

- **It 0–1:** how A2A actually moves a task between independent services — message/task/context identity, streaming status updates, trace propagation, parallel fan-out and merge, and capability discovery from Agent Cards.
- **It 2:** the MCP client/server handshake, tool discovery, and why MCP is "vertical" (agent↔its own tools) vs A2A "horizontal" (agent↔peers).
- **It 3:** ReAct tool-calling, durable graph state, and human-in-the-loop via `interrupt()` mapped onto a protocol pause.
- **It 4–6:** resilience patterns, distributed tracing across a mesh, and evaluating a multi-agent system.
- **It 7:** how the whole thing runs in the cloud and where the model API fits.
