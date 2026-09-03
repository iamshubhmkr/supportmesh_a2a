"""Single chokepoint for all LLM access.

Responsibilities (all enforced here so agent code stays clean):
  * model routing  -> tier="fast" (Haiku) | tier="reasoning" (Sonnet)
  * provider switch -> "mock" (offline, deterministic) | "replay" (recorded real
                       responses, $0) | "bedrock" (Converse API)
  * tool use       -> Converse toolConfig: the model picks a tool + arguments
  * structured out -> a forced tool call validated into a pydantic model
  * token regulation -> a per-call input budget (old content truncated to fit),
                       estimates calibrated from real usage, cache-read accounting
  * real-life Bedrock -> adaptive retries + timeouts (botocore), a per-model
                       concurrency cap, throttle fallback reasoning -> fast,
                       opt-in prompt caching (cachePoint)
  * L1 cache       -> Redis (or in-memory) keyed by hash(model, system, messages)
  * budget breaker -> raises BudgetExceeded BEFORE a paid call past MAX_SESSION_USD
  * cost tracking  -> records tokens/USD per agent via CostTracker

INTERVIEW NOTE: no agent calls boto3 directly. One module owns cost + routing,
so "how do you control spend across a multi-agent system?" has a code answer.
Tool use lives here too (not in langchain-aws' ChatBedrockConverse) for the same
reason: a ReAct loop's tool-call turns must hit the same budget breaker, cache and
cost counters as every other call, or the spend story has a hole in it.
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
import uuid
from pathlib import Path
from typing import Any, Callable, TypeVar

import structlog
from pydantic import BaseModel, Field, ValidationError

from shared.config import Settings, get_settings
from shared.costs import CostTracker, GLOBAL_SESSION, price_for

logger = structlog.get_logger("llm")


class BudgetExceeded(RuntimeError):
    """Raised before a paid LLM call when the session cost cap is hit."""


class StructuredOutputError(RuntimeError):
    """The model did not produce arguments that validate against the schema."""


# ---- tool-use payloads (OUR shapes; Converse wire format is built privately) ---
class ToolSpec(BaseModel):
    """A tool the model may call. `input_schema` is JSON Schema — exactly what
    MCP `list_tools` returns, so discovered MCP tools map 1:1 onto this."""
    name: str
    description: str = ""
    input_schema: dict = Field(default_factory=lambda: {"type": "object", "properties": {}})


class ToolCall(BaseModel):
    id: str
    name: str
    arguments: dict = Field(default_factory=dict)


class LLMResponse(BaseModel):
    text: str = ""
    tool_calls: list[ToolCall] = Field(default_factory=list)
    # "end_turn" | "tool_use" | "max_tokens" | ... (Converse stopReason)
    stop_reason: str = "end_turn"
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    model_id: str = ""
    fallback: bool = False   # served by the fast model after the reasoning model throttled

    def as_message(self) -> dict:
        """This response as the assistant message to append to the conversation
        before feeding tool results back (the ReAct loop's bookkeeping)."""
        m: dict = {"role": "assistant", "text": self.text}
        if self.tool_calls:
            m["tool_calls"] = [tc.model_dump() for tc in self.tool_calls]
        return m


def tool_result_message(results: list[dict]) -> dict:
    """Build the user-role message that carries tool results back to the model.
    results = [{"id": <tool_call.id>, "content": <json-able>, "is_error": bool}]"""
    return {"role": "user", "text": "", "tool_results": results}


TModel = TypeVar("TModel", bound=BaseModel)


def _cache_key(model_id: str, system: str, messages: list[dict],
               max_tokens: int = 1024, temperature: float = 0.2,
               tools: list[dict] | None = None) -> str:
    # include max_tokens + temperature (+ tool schemas) so calls that differ only
    # in those params don't collide on the same cache entry.
    blob = json.dumps([model_id, system, messages, max_tokens, temperature, tools],
                      sort_keys=True, default=str)
    return "llm:" + hashlib.sha256(blob.encode()).hexdigest()


# ---- token regulation ----------------------------------------------------------
# Claude has no public tokenizer; ~4 chars/token is the usual estimate. We
# CALIBRATE it from every real response (prompt chars / reported input tokens,
# EMA, bounded) so the budget breaker and the input budget track reality.
_CHARS_PER_TOKEN = 4.0
_CPT_LOCK = threading.Lock()


def _observe_ratio(prompt_chars: int, input_tokens: int) -> None:
    global _CHARS_PER_TOKEN
    if input_tokens <= 0 or prompt_chars <= 0:
        return
    ratio = max(2.0, min(6.0, prompt_chars / input_tokens))
    with _CPT_LOCK:
        _CHARS_PER_TOKEN = 0.8 * _CHARS_PER_TOKEN + 0.2 * ratio


def estimate_tokens(text: str) -> int:
    return int(len(text) / _CHARS_PER_TOKEN) + 1


def _message_chars(messages: list[dict]) -> int:
    n = 0
    for m in messages:
        n += len(m.get("text", "") or "")
        if m.get("tool_calls"):
            n += len(json.dumps(m["tool_calls"], default=str))
        if m.get("tool_results"):
            n += len(json.dumps(m["tool_results"], default=str))
    return n


def _prompt_chars(system: str, messages: list[dict], tools: list[ToolSpec] | None) -> int:
    n = len(system) + _message_chars(messages)
    if tools:
        n += sum(len(json.dumps(t.model_dump(), default=str)) for t in tools)
    return n


def _estimate_usd(model_id: str, system: str, messages: list[dict], max_tokens: int,
                  tools: list[ToolSpec] | None = None) -> float:
    """Conservative pre-call cost estimate: count the prompt (calibrated
    chars/token, tool schemas included — they are prompt tokens too) and assume
    the full max_tokens of output."""
    return price_for(model_id, estimate_tokens(" " * _prompt_chars(system, messages, tools)),
                     max_tokens)


def fit_to_budget(system: str, messages: list[dict], tools: list[ToolSpec] | None,
                  max_input_tokens: int) -> tuple[list[dict], int]:
    """Enforce the per-call input budget by TRUNCATING the content of the oldest
    messages first (long tool results, old turns). Messages are never removed:
    a toolUse must keep its toolResult or Converse rejects the conversation.
    The most recent message is never touched. Returns (messages, chars_cut)."""
    budget_chars = int(max_input_tokens * _CHARS_PER_TOKEN)
    total = _prompt_chars(system, messages, tools)
    if total <= budget_chars:
        return messages, 0
    cut = 0
    out = [dict(m) for m in messages]
    for m in out[:-1]:
        if total <= budget_chars:
            break
        if m.get("tool_results"):
            trs = []
            for tr in m["tool_results"]:
                blob = json.dumps(tr.get("content"), default=str)
                if len(blob) > 200:
                    trs.append({**tr, "content": f"[truncated {len(blob)} chars of tool output]"})
                    cut += len(blob) - 60
                    total -= len(blob) - 60
                else:
                    trs.append(tr)
            m["tool_results"] = trs
        if total > budget_chars and len(m.get("text") or "") > 200:
            text = m["text"]
            m["text"] = text[:120] + " …[truncated]"
            cut += len(text) - 135
            total -= len(text) - 135
    return out, cut


def _set_attr(sp, key: str, value) -> None:
    """Set a span attribute if tracing is active (sp is None when it isn't)."""
    if sp is not None:
        try:
            sp.set_attribute(key, value)
        except Exception:
            pass


def session_cost(session: str, redis_client=None) -> float:
    """Total USD spent so far in a budget session (e.g. a conversation's context_id),
    read from the same shared counter the budget breaker uses."""
    s = get_settings()
    return _default_tracker(s, redis_client or _default_redis(s)).session_usd(session)


_SHARED_TRACKER: CostTracker | None = None

# tri-state: None = not attempted yet; False = attempted and unreachable (don't
# re-pay the connect timeout on every LLM call); a client = connected.
_DEFAULT_REDIS: Any = None


def _default_redis(settings: Settings):
    """Process-wide Redis client for the LLM layer when CACHE_BACKEND=redis.

    WHY: without this, the L1 cache and the Redis cost counters were dead code in
    the running mesh — every agent constructed LLMClient() bare, spend stayed in
    process memory, and `make costs` read an empty Redis after a live demo. Same
    try-once-then-degrade pattern as the task store."""
    global _DEFAULT_REDIS
    if settings.cache_backend != "redis":
        return None
    if _DEFAULT_REDIS is None:
        from shared.redis_util import redis_or_none
        _DEFAULT_REDIS = redis_or_none(settings.redis_url, feature="llm") or False
    return _DEFAULT_REDIS or None


def _default_tracker(settings: Settings, redis_client) -> CostTracker:
    """A process-shared CostTracker so per-session spend AGGREGATES across the many
    short-lived LLMClient instances in one conversation (each graph node makes one).
    With Redis it's shared via Redis; in memory mode it's a singleton."""
    if redis_client is not None:
        return CostTracker(redis_client, ttl_seconds=settings.budget_window_seconds)
    global _SHARED_TRACKER
    if _SHARED_TRACKER is None:
        _SHARED_TRACKER = CostTracker(ttl_seconds=settings.budget_window_seconds)
    return _SHARED_TRACKER


# per-model in-flight cap: Bedrock throttles per account/model; a burst of parallel
# agent turns must queue here rather than all hit ThrottlingException at once.
_SEMAPHORES: dict[str, threading.BoundedSemaphore] = {}
_SEM_LOCK = threading.Lock()


def _semaphore(model_id: str, limit: int) -> threading.BoundedSemaphore:
    with _SEM_LOCK:
        sem = _SEMAPHORES.get(model_id)
        if sem is None:
            sem = _SEMAPHORES[model_id] = threading.BoundedSemaphore(max(1, limit))
        return sem


_THROTTLE_CODES = {"ThrottlingException", "ServiceUnavailableException",
                   "ModelNotReadyException", "TooManyRequestsException"}


class LLMClient:
    def __init__(self, agent: str, settings: Settings | None = None,
                 redis_client=None, cost_tracker: CostTracker | None = None,
                 session: str | None = None):
        self.agent = agent
        self.s = settings or get_settings()
        # the budget session: defaults to a single global rolling window, but a
        # caller can pass a context_id to get a per-conversation budget.
        self.session = session or GLOBAL_SESSION
        # explicit redis_client wins (tests); otherwise CACHE_BACKEND=redis wires
        # the shared client so cache + counters + budget span all agent processes.
        self._redis = redis_client if redis_client is not None else _default_redis(self.s)
        self.costs = cost_tracker or _default_tracker(self.s, self._redis)
        self._bedrock = None  # lazily created boto3 client

    # ---- public API ---------------------------------------------------------
    def complete(self, system: str, messages: list[dict], tier: str = "fast",
                 max_tokens: int = 1024, temperature: float = 0.2,
                 cacheable: bool = True) -> str:
        """Return assistant text. `messages` = [{"role": "...", "text": "..."}]."""
        return self._run(system, messages, tier=tier, max_tokens=max_tokens,
                         temperature=temperature, cacheable=cacheable).text

    def complete_with_tools(self, system: str, messages: list[dict],
                            tools: list[ToolSpec], tier: str = "fast",
                            tool_choice: str | dict = "auto",
                            max_tokens: int = 1024, temperature: float = 0.2,
                            cacheable: bool = False) -> LLMResponse:
        """One model turn that may end in tool calls (Converse toolConfig).

        tool_choice: "auto" (model decides) | "any" (must call some tool) |
                     {"name": ...} (must call that tool).
        Not cached by default: a tool-loop turn is one step of a stateful
        trajectory, and a stale cached decision is worse than a cheap Haiku call.
        """
        return self._run(system, messages, tier=tier, max_tokens=max_tokens,
                         temperature=temperature, tools=tools,
                         tool_choice=tool_choice, cacheable=cacheable)

    def complete_structured(self, system: str, messages: list[dict],
                            schema: type[TModel], tier: str = "fast",
                            max_tokens: int = 1024, temperature: float = 0.0,
                            cacheable: bool = True) -> TModel:
        """Force the model to emit `schema` as a tool call and validate it.

        WHY: "ask for JSON, then json.loads" fails on a real model often enough
        (prose around the JSON, trailing commas) that routing would flake. A forced
        tool call is the Converse-native way to get schema-shaped output; pydantic
        validation is the contract. One retry with the validation error fed back."""
        name = "emit_" + re.sub(r"[^a-zA-Z0-9_]", "_", schema.__name__).lower()
        tool = ToolSpec(name=name, description=schema.__doc__ or f"Emit a {schema.__name__}.",
                        input_schema=schema.model_json_schema())
        convo = list(messages)
        last_err: Exception | None = None
        for _attempt in range(2):
            resp = self._run(system, convo, tier=tier, max_tokens=max_tokens,
                             temperature=temperature, tools=[tool],
                             tool_choice={"name": name}, cacheable=cacheable)
            call = next((c for c in resp.tool_calls if c.name == name), None)
            if call is None:
                last_err = StructuredOutputError("model returned no tool call")
            else:
                try:
                    return schema.model_validate(call.arguments)
                except ValidationError as e:
                    last_err = e
            # feed the failure back and try once more (still one cheap Haiku call)
            convo = convo + [resp.as_message(), tool_result_message([{
                "id": call.id if call else uuid.uuid4().hex, "is_error": True,
                "content": f"Invalid arguments: {last_err}. Emit valid {schema.__name__}.",
            }])]
        raise StructuredOutputError(str(last_err))

    async def acomplete(self, system: str, messages: list[dict], tier: str = "fast",
                        max_tokens: int = 1024, temperature: float = 0.2,
                        cacheable: bool = True) -> str:
        """complete() off the event loop.

        WHY: boto3 and the Redis cache are blocking, but A2A handlers are async —
        a live Bedrock call would stall the whole service's event loop for seconds
        (async-first rule). to_thread copies contextvars, so the llm.complete span
        stays in the caller's trace."""
        import asyncio
        return await asyncio.to_thread(self.complete, system, messages, tier=tier,
                                       max_tokens=max_tokens, temperature=temperature,
                                       cacheable=cacheable)

    async def acomplete_with_tools(self, *args, **kwargs) -> LLMResponse:
        import asyncio
        return await asyncio.to_thread(self.complete_with_tools, *args, **kwargs)

    async def acomplete_structured(self, *args, **kwargs):
        import asyncio
        return await asyncio.to_thread(self.complete_structured, *args, **kwargs)

    # ---- the one path every call takes ---------------------------------------
    def _run(self, system: str, messages: list[dict], tier: str, max_tokens: int,
             temperature: float, tools: list[ToolSpec] | None = None,
             tool_choice: str | dict = "auto", cacheable: bool = True) -> LLMResponse:
        from shared.telemetry import span

        model_id = self.s.model_reason if tier == "reasoning" else self.s.model_fast
        tool_dicts = [t.model_dump() for t in tools] if tools else None
        # token regulation: fit the prompt under the per-call input budget
        messages, cut = fit_to_budget(system, messages, tools, self.s.max_input_tokens)
        # GenAI semantic-convention span attributes (visible in Jaeger).
        import time as _time
        from shared.metrics import inc, observe
        t0 = _time.perf_counter()
        with span("llm.complete", **{
            "gen_ai.operation.name": "chat",
            "gen_ai.system": self.s.llm_provider,
            "gen_ai.request.model": model_id,
            "supportmesh.agent": self.agent,
            "supportmesh.tools": len(tools or []),
            "supportmesh.prompt_chars_cut": cut,
        }) as sp:
            # 1) cache (deterministic prompts only benefit, but safe for all)
            ck = _cache_key(model_id, system, messages, max_tokens, temperature, tool_dicts)
            cached = self._cache_get(ck) if cacheable else None
            if cached is not None:
                _set_attr(sp, "supportmesh.cache_hit", True)
                inc("supportmesh_llm_calls_total", agent=self.agent, model=model_id, outcome="cache_hit")
                return cached
            _set_attr(sp, "supportmesh.cache_hit", False)

            # 2) dispatch
            provider = self.s.llm_provider
            if provider == "mock":
                resp = _mock_respond(self.agent, system, messages, model_id, tools, tool_choice)
            elif provider == "replay":
                resp = _replay_get(self.s, ck)
                if resp is None:
                    logger.warning("replay_miss", agent=self.agent, key=ck[:16])
                    resp = _mock_respond(self.agent, system, messages, model_id, tools,
                                         tool_choice)
            else:
                # 3) budget breaker — only guards real spend. Estimate this call's
                # cost and refuse BEFORE spending if it would cross the cap (so the
                # crossing call can't slip through, unlike a purely after-the-fact check).
                spent = self.costs.session_usd(self.session)
                estimate = _estimate_usd(model_id, system, messages, max_tokens, tools)
                if spent + estimate >= self.s.max_session_usd:
                    raise BudgetExceeded(
                        f"session '{self.session}' spend {spent:.4f} + est {estimate:.4f} "
                        f">= cap {self.s.max_session_usd}"
                    )
                resp = self._bedrock_converse(model_id, system, messages, max_tokens,
                                              temperature, tools, tool_choice)
                _observe_ratio(_prompt_chars(system, messages, tools), resp.input_tokens)
                if self.s.llm_record:
                    _replay_put(self.s, ck, resp)

            # mock/replay make no real spend, so they must record $0 (keeps
            # `make costs` honest); token counts are still recorded for visibility.
            price_model = resp.model_id or model_id
            if provider != "bedrock":
                price_model = "mock"
            usd = self.costs.record(self.agent, price_model, resp.input_tokens,
                                    resp.output_tokens, session=self.session,
                                    cache_read_tokens=resp.cache_read_tokens,
                                    cache_write_tokens=resp.cache_write_tokens)
            _set_attr(sp, "gen_ai.usage.input_tokens", resp.input_tokens)
            _set_attr(sp, "gen_ai.usage.output_tokens", resp.output_tokens)
            _set_attr(sp, "gen_ai.usage.cache_read_input_tokens", resp.cache_read_tokens)
            _set_attr(sp, "gen_ai.response.finish_reasons", resp.stop_reason)
            _set_attr(sp, "gen_ai.response.model", resp.model_id or model_id)
            _set_attr(sp, "supportmesh.fallback", resp.fallback)
            _set_attr(sp, "supportmesh.cost_usd", usd)
            if resp.tool_calls:
                _set_attr(sp, "gen_ai.tool.names", ",".join(c.name for c in resp.tool_calls))
            if cacheable:
                self._cache_set(ck, resp)
            inc("supportmesh_llm_calls_total", agent=self.agent, model=resp.model_id or model_id,
                outcome="fallback" if resp.fallback else "ok")
            inc("supportmesh_llm_tokens_total", resp.input_tokens, agent=self.agent, direction="input")
            inc("supportmesh_llm_tokens_total", resp.output_tokens, agent=self.agent, direction="output")
            if resp.cache_read_tokens:
                inc("supportmesh_llm_tokens_total", resp.cache_read_tokens, agent=self.agent,
                    direction="cache_read")
            observe("supportmesh_llm_latency_seconds", _time.perf_counter() - t0, agent=self.agent)
            return resp

    # ---- cache helpers ------------------------------------------------------
    def _cache_get(self, key: str) -> LLMResponse | None:
        if self._redis is None:
            return None
        v = self._redis.get(key)
        if v is None:
            return None
        v = v.decode() if isinstance(v, bytes) else v
        try:
            return LLMResponse.model_validate_json(v)
        except Exception:
            # pre-tool-use entries were bare text; still a valid completion
            return LLMResponse(text=v)

    def _cache_set(self, key: str, value: LLMResponse) -> None:
        if self._redis is None:
            return
        self._redis.set(key, value.model_dump_json(), ex=self.s.cache_ttl_seconds)

    # ---- bedrock ------------------------------------------------------------
    def _client(self):
        if self._bedrock is None:
            import boto3  # imported lazily so offline/mock needs no boto3
            from botocore.config import Config
            # WHY adaptive retries + explicit timeouts: Bedrock throttles per
            # model; botocore's client-side rate limiter backs off before we ever
            # see ThrottlingException, and a hung read can't stall a turn forever.
            self._bedrock = boto3.client(
                "bedrock-runtime", region_name=self.s.aws_region,
                config=Config(retries={"max_attempts": self.s.bedrock_max_attempts,
                                       "mode": "adaptive"},
                              connect_timeout=self.s.bedrock_connect_timeout_seconds,
                              read_timeout=self.s.bedrock_read_timeout_seconds))
        return self._bedrock

    def _bedrock_converse(self, model_id, system, messages, max_tokens, temperature,
                          tools: list[ToolSpec] | None, tool_choice) -> LLMResponse:
        try:
            return self._converse_once(model_id, system, messages, max_tokens, temperature,
                                       tools, tool_choice)
        except Exception as exc:  # noqa: BLE001 - classify below
            code = getattr(exc, "response", {}).get("Error", {}).get("Code", "")
            fallback = (self.s.fallback_on_throttle and code in _THROTTLE_CODES
                        and model_id == self.s.model_reason
                        and self.s.model_fast != model_id)
            if not fallback:
                raise
            # WHY: a throttled Sonnet must not fail the customer's turn; Haiku
            # answers instead and the span/cost record say so (supportmesh.fallback).
            logger.warning("llm_fallback", agent=self.agent, from_model=model_id,
                           to_model=self.s.model_fast, reason=code)
            resp = self._converse_once(self.s.model_fast, system, messages, max_tokens,
                                       temperature, tools, tool_choice)
            resp.fallback = True
            return resp

    def _converse_once(self, model_id, system, messages, max_tokens, temperature,
                       tools, tool_choice) -> LLMResponse:
        use_cache = self.s.bedrock_prompt_cache and "anthropic" in model_id
        kwargs: dict[str, Any] = dict(
            modelId=model_id,
            system=_system_blocks(system, use_cache),
            messages=_to_converse_messages(messages),
            inferenceConfig={"maxTokens": max_tokens, "temperature": temperature},
        )
        if tools:
            kwargs["toolConfig"] = _to_tool_config(tools, tool_choice, use_cache)
        with _semaphore(model_id, self.s.llm_max_concurrency):
            resp = self._client().converse(**kwargs)
        out = _from_converse_response(resp)
        out.model_id = model_id
        return out


# ---- Converse wire-format adapters (kept private; agents never see them) -----
def _system_blocks(system: str, use_cache: bool) -> list[dict]:
    if not system:
        return []
    blocks: list[dict] = [{"text": system}]
    if use_cache:
        # everything before the cachePoint (the static system prompt) is cached
        # server-side; repeated calls bill it at the cache-read rate.
        blocks.append({"cachePoint": {"type": "default"}})
    return blocks


def _to_converse_messages(messages: list[dict]) -> list[dict]:
    """Our message dicts -> Converse `messages`. Supports plain text turns, an
    assistant turn carrying tool_calls (toolUse blocks) and a user turn carrying
    tool_results (toolResult blocks)."""
    out: list[dict] = []
    for m in messages:
        content: list[dict] = []
        if m.get("text"):
            content.append({"text": m["text"]})
        for tc in m.get("tool_calls") or []:
            content.append({"toolUse": {"toolUseId": tc["id"], "name": tc["name"],
                                        "input": tc.get("arguments") or {}}})
        for tr in m.get("tool_results") or []:
            payload = tr.get("content")
            block = {"json": payload} if isinstance(payload, (dict, list)) else {"text": str(payload)}
            item = {"toolUseId": tr["id"], "content": [block]}
            if tr.get("is_error"):
                item["status"] = "error"
            content.append({"toolResult": item})
        if content:
            out.append({"role": m["role"], "content": content})
    return out


def _to_tool_config(tools: list[ToolSpec], tool_choice: str | dict,
                    use_cache: bool = False) -> dict:
    cfg: dict[str, Any] = {"tools": [
        {"toolSpec": {"name": t.name, "description": t.description or t.name,
                      "inputSchema": {"json": t.input_schema}}}
        for t in tools
    ]}
    if use_cache:
        cfg["tools"].append({"cachePoint": {"type": "default"}})  # tool schemas are static
    if isinstance(tool_choice, dict) and tool_choice.get("name"):
        cfg["toolChoice"] = {"tool": {"name": tool_choice["name"]}}
    elif tool_choice == "any":
        cfg["toolChoice"] = {"any": {}}
    else:
        cfg["toolChoice"] = {"auto": {}}
    return cfg


def _from_converse_response(resp: dict) -> LLMResponse:
    text_parts: list[str] = []
    calls: list[ToolCall] = []
    for block in resp["output"]["message"].get("content", []):
        if "text" in block:
            text_parts.append(block["text"])
        elif "toolUse" in block:
            tu = block["toolUse"]
            calls.append(ToolCall(id=tu["toolUseId"], name=tu["name"],
                                  arguments=dict(tu.get("input") or {})))
    u = resp.get("usage", {})
    return LLMResponse(text="".join(text_parts), tool_calls=calls,
                       stop_reason=resp.get("stopReason", "end_turn"),
                       input_tokens=int(u.get("inputTokens", 0)),
                       output_tokens=int(u.get("outputTokens", 0)),
                       cache_read_tokens=int(u.get("cacheReadInputTokens", 0)),
                       cache_write_tokens=int(u.get("cacheWriteInputTokens", 0)))


# ---- record / replay of real responses ---------------------------------------
# WHY: the mock is a heuristic. One live run with LLM_RECORD=1 captures real
# Bedrock responses keyed by the same hash as the L1 cache; LLM_PROVIDER=replay
# then serves them at $0, so evals regress against real model behaviour in CI.
def _replay_path(s: Settings, key: str) -> Path:
    return Path(s.replay_dir) / (key.split(":", 1)[1] + ".json")


def _replay_get(s: Settings, key: str) -> LLMResponse | None:
    p = _replay_path(s, key)
    if not p.exists():
        return None
    try:
        return LLMResponse.model_validate_json(p.read_text())
    except Exception:
        return None


def _replay_put(s: Settings, key: str, resp: LLMResponse) -> None:
    try:
        p = _replay_path(s, key)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(resp.model_dump_json(indent=1))
    except OSError as exc:
        logger.warning("replay_record_failed", error=str(exc))


# ---- deterministic mock so the mesh runs with zero AWS ----------------------
# A mock policy decides tool calls for one agent: fn(system, messages, tools) ->
# LLMResponse | None (None = fall through to the generic text mock).
#
# INTERVIEW NOTE: with a real model the *model* picks tools from the schemas it
# discovered over MCP. The mock provider can't reason, so each agent registers a
# scripted stand-in policy — the same idea as `_mock_route` for routing. It keeps
# the ReAct loop, the MCP tool calls and the interrupt() fully testable at $0;
# recorded-replay of real Bedrock turns (LLM_PROVIDER=replay) is the next step up.
MockPolicy = Callable[[str, list[dict], list[ToolSpec]], "LLMResponse | None"]
_MOCK_POLICIES: dict[str, MockPolicy] = {}


def register_mock_policy(agent: str, policy: MockPolicy) -> None:
    _MOCK_POLICIES[agent] = policy


def _mock_respond(agent: str, system: str, messages: list[dict], model_id: str,
                  tools: list[ToolSpec] | None, tool_choice: str | dict) -> LLMResponse:
    if tools:
        policy = _MOCK_POLICIES.get(agent)
        if policy is not None:
            resp = policy(system, messages, tools)
            if resp is not None:
                return _with_mock_usage(resp, system, messages)
        # forced tool (structured output): the legacy text heuristics already
        # produce the right JSON for routing/grading — emit it as the tool's args.
        forced = tool_choice.get("name") if isinstance(tool_choice, dict) else None
        if forced or tool_choice == "any":
            name = forced or tools[0].name
            text, ti, to = _mock_complete(system, messages, model_id)
            try:
                args = json.loads(text)
                if not isinstance(args, dict):
                    args = {}
            except Exception:
                args = {}
            return LLMResponse(tool_calls=[ToolCall(id=uuid.uuid4().hex, name=name,
                                                    arguments=args)],
                               stop_reason="tool_use", input_tokens=ti, output_tokens=to)
    text, ti, to = _mock_complete(system, messages, model_id)
    return LLMResponse(text=text, input_tokens=ti, output_tokens=to)


def _with_mock_usage(resp: LLMResponse, system: str, messages: list[dict]) -> LLMResponse:
    if not resp.input_tokens:
        resp.input_tokens = (len(system) + _message_chars(messages)) // 4
    if not resp.output_tokens:
        resp.output_tokens = max(1, len(resp.model_dump_json()) // 4)
    if resp.tool_calls and resp.stop_reason == "end_turn":
        resp.stop_reason = "tool_use"
    return resp


def _last_user_text(messages: list[dict]) -> str:
    for m in reversed(messages):
        if m.get("role") == "user" and m.get("text"):
            return m["text"]
    return messages[-1].get("text", "") if messages else ""


def _mock_complete(system: str, messages: list[dict], model_id: str) -> tuple[str, int, int]:
    """Heuristic stand-in for an LLM. Keys off intent hints in the system prompt
    so Front Desk routing and specialist replies are reproducible in tests."""
    last = _last_user_text(messages)
    lo = last.lower()
    s_lo = system.lower()

    if "grade" in s_lo or "judge" in s_lo:
        # deterministic stand-in judge: a substantive reply with no failure markers
        # counts as resolving the issue. Real Bedrock does real grading.
        bad = any(w in lo for w in ("couldn't", "could not", "didn't respond",
                                    "unavailable", "proceed without", "no reply"))
        out = json.dumps({"pass": len(last) > 20 and not bad})
    elif "delegation plan" in s_lo:
        # a plan = one independent step per matching department; a replan (results
        # already present) adds nothing — real Bedrock may chain or retry.
        if "results so far" in lo:
            out = json.dumps({"steps": []})
        else:
            out = json.dumps({"steps": [{"department": d, "request": last, "depends_on": []}
                                        for d in _mock_route(lo, system)]})
    elif "classify" in s_lo or "route" in s_lo:
        out = json.dumps({"departments": _mock_route(lo, system)})
    elif "synthesi" in s_lo or "merge" in s_lo or "final reply" in s_lo:
        # strip the untrusted-data delimiters back to "- dept: text" lines
        body = re.sub(r"<<<(\w+) \(untrusted[^>]*>>>\n?", r"- \1: ", last)
        body = re.sub(r"\n?<<<end \w+>>>", "", body)
        out = ("Thanks for reaching out — here's what I found:\n" + body)
    else:
        out = f"[mock:{('sonnet' if 'sonnet' in model_id else 'haiku')}] {last[:240]}"

    in_tok = (len(system) + len(last)) // 4
    out_tok = len(out) // 4
    return out, in_tok, out_tok


def _mock_route(message_lo: str, system: str) -> list[str]:
    """Deterministic stand-in for LLM routing.

    Reads the capability catalog embedded in the system prompt (the first {...}
    block — it has no nested braces) and selects departments whose tags appear in
    the message. This keeps routing genuinely card-driven: a new department with
    new tags is routable with no code change. Falls back to a small keyword
    heuristic when no catalog is supplied (e.g. direct unit-test calls).
    """
    m = re.search(r"\{[^{}]*\}", system)
    catalog = {}
    if m:
        try:
            catalog = json.loads(m.group(0))
        except Exception:
            catalog = {}

    if catalog:
        depts: list[str] = []
        for name, tags in catalog.items():
            if not isinstance(tags, list):
                continue
            if any(len(str(t)) >= 3 and (str(t).lower() in message_lo
                                         or str(t).lower().rstrip("s") in message_lo)
                   for t in tags):
                depts.append(name)
        return depts

    depts = []
    if any(w in message_lo for w in ("charge", "charged", "refund", "bill", "payment", "money")):
        depts.append("billing")
    if any(w in message_lo for w in ("ship", "order", "deliver", "track", "package", "arrive")):
        depts.append("order")
    if any(w in message_lo for w in ("policy", "return", "warranty", "how do i", "how to")):
        depts.append("knowledge")
    return depts
