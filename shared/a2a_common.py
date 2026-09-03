"""Shared A2A plumbing used by every agent.

Keeps all protocol touchpoints in ONE module so SDK churn (a2a-sdk is young)
touches a single file. Verified against a2a-sdk==1.1.0.

Dual transport:
  * http  -> real A2A server (FastAPI) + real A2A client between containers.
  * inproc-> a process-local registry so the whole mesh runs in one process
             for tests/dev. Same handler logic either way.
"""
from __future__ import annotations

import json
import uuid
from typing import Awaitable, Callable

import structlog

from shared.schemas import DelegationResult

logger = structlog.get_logger("a2a")

# A handler turns a customer/peer message into a DelegationResult.
Handler = Callable[[str, str], Awaitable[DelegationResult]]

# ---- in-process peer registry (a2a_mode=inproc) -----------------------------
# Holds both the handler and the Agent Card so Front Desk can discover peers the
# same way in-process as it would over HTTP (read the card, route by its tags).
_REGISTRY: dict[str, Handler] = {}
_CARDS: dict[str, object] = {}


def register_peer(name: str, handler: Handler, card: object | None = None) -> None:
    _REGISTRY[name] = handler
    if card is not None:
        _CARDS[name] = card


def get_peer(name: str) -> Handler | None:
    return _REGISTRY.get(name)


def registered_cards() -> dict[str, object]:
    """name -> AgentCard for every locally-registered peer (inproc discovery)."""
    return dict(_CARDS)


def clear_registry() -> None:
    _REGISTRY.clear()
    _CARDS.clear()


# ---- Agent Card construction (a2a-sdk 1.1.0, protobuf) ----------------------
def build_card(name: str, description: str, url: str, skills: list[dict],
               version: str = "1.0.0"):
    """skills = [{"id","name","description","tags":[...]}]."""
    from a2a.types import AgentCard, AgentSkill, AgentCapabilities, AgentInterface
    from a2a.utils.constants import TransportProtocol

    # WHY: in a2a-sdk 1.1.0 (protobuf) AgentCard has NO top-level `url`; the
    # endpoint lives in supported_interfaces. Without this the client raises
    # "no compatible transports found." JSONRPC is the transport make_app mounts.
    card = AgentCard(
        name=name,
        description=description,
        version=version,
        capabilities=AgentCapabilities(streaming=True, push_notifications=False),
        default_input_modes=["text/plain"],
        default_output_modes=["text/plain", "application/json"],
        supported_interfaces=[
            AgentInterface(protocol_binding=TransportProtocol.JSONRPC, url=url),
        ],
        skills=[
            AgentSkill(id=s["id"], name=s["name"], description=s["description"],
                       tags=s.get("tags", []))
            for s in skills
        ],
    )
    # WHY: when auth is on, the card must SAY so — discovery is the contract, and
    # a peer reading this card learns it needs a bearer JWT before calling us
    # (rather than finding out from a 401).
    from shared.config import get_settings
    if get_settings().auth_secret:
        from a2a.types import HTTPAuthSecurityScheme, SecurityRequirement, StringList
        card.security_schemes["department_jwt"].http_auth_security_scheme.CopyFrom(
            HTTPAuthSecurityScheme(
                scheme="bearer", bearer_format="JWT",
                description="HS256 JWT signed with the shared department secret; "
                            "`sub` = the calling department."))
        card.security_requirements.append(
            SecurityRequirement(schemes={"department_jwt": StringList()}))
    return card


# tasks a client asked us to cancel; handlers poll this between steps
_CANCELED: set[str] = set()


def is_canceled(task_id: str) -> bool:
    return task_id in _CANCELED


# ---- Generic executor: wraps a Handler, emits A2A lifecycle events ----------
def make_executor(handler: Handler):
    """Build an AgentExecutor whose execute() drives the task lifecycle from a
    plain async Handler. INPUT_REQUIRED is signalled by the handler returning
    state='input_required'."""
    from a2a.server.agent_execution import AgentExecutor, RequestContext
    from a2a.server.events import EventQueue
    from a2a.server.tasks import TaskUpdater
    from a2a.helpers.proto_helpers import new_text_part, new_task
    from a2a.types import TaskState

    class _Exec(AgentExecutor):
        async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
            from shared.telemetry import span
            up = TaskUpdater(event_queue, context.task_id, context.context_id)
            # WHY: the protocol requires an actual Task to be enqueued before any
            # status-update event (submit()/start_work() only emit status events).
            # Enqueue the Task first for a brand-new request; on resume it exists.
            if context.current_task is None:
                await event_queue.enqueue_event(new_task(
                    context.task_id, context.context_id, TaskState.TASK_STATE_SUBMITTED))
            await up.start_work()
            text = context.get_user_input()
            # WHY: a specialist's progress ("calling find_charges") is streamed as
            # WORKING status updates carrying a message, so the caller's task board
            # sees the agent think instead of a silent gap until the terminal state.
            import asyncio
            from shared.tool_agent import set_progress_sink, reset_progress_sink
            loop = asyncio.get_running_loop()

            def _progress(msg: str) -> None:
                asyncio.run_coroutine_threadsafe(
                    up.update_status(TaskState.TASK_STATE_WORKING,
                                     up.new_agent_message([new_text_part(msg)])), loop)

            token = set_progress_sink(_progress)
            try:
                # span joins the caller's trace via the context attached in middleware
                with span("a2a.execute", task_id=context.task_id or ""):
                    result = await handler(text, context.context_id or "")
            except Exception:
                # WHY: never leak a stack trace across the A2A boundary
                # (architecture rule). Map to FAILED with a human-readable message.
                logger.exception("handler_error", task_id=context.task_id,
                                 context_id=context.context_id)
                await up.failed(up.new_agent_message([new_text_part(
                    "This department hit an internal error and could not complete "
                    "the request. Please try again shortly."
                )]))
                return
            finally:
                reset_progress_sink(token)
                _CANCELED.discard(context.task_id)   # the task is over; forget the flag

            if result.artifact is not None:
                await up.add_artifact(
                    [new_text_part(json.dumps(result.artifact))],
                    name=f"{result.agent}_result",
                )
            msg = up.new_agent_message([new_text_part(result.text)])

            if result.state == "input_required":
                await up.requires_input(msg)
            elif result.state == "rejected":
                await up.reject(msg)
            elif result.state == "failed":
                await up.failed(msg)
            else:
                await up.complete(msg)

        async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
            # Marks the task CANCELED for the protocol. The running handler is
            # cooperative, not preempted: it sees `is_canceled(task_id)` between
            # tool calls and stops there (honest limitation: an in-flight Bedrock
            # call completes first).
            _CANCELED.add(context.task_id)
            logger.info("task_cancel_requested", task_id=context.task_id)
            up = TaskUpdater(event_queue, context.task_id, context.context_id)
            await up.cancel()

    return _Exec()


# ---- FastAPI app hosting card + A2A routes + /health ------------------------
def _make_task_store():
    """Redis-backed store (tasks survive restart) when TASK_STORE_BACKEND=redis and
    Redis is reachable; otherwise in-memory. Tests default to memory (no infra)."""
    from a2a.server.tasks.inmemory_task_store import InMemoryTaskStore
    from shared.config import get_settings

    s = get_settings()
    if s.task_store_backend == "redis":
        from shared.redis_util import redis_or_none
        client = redis_or_none(s.redis_url, feature="task_store")
        if client is not None:
            from shared.task_store import RedisTaskStore
            logger.info("task_store", backend="redis")
            return RedisTaskStore(client)
    return InMemoryTaskStore()


def make_app(card, handler: Handler, ready_check=None, department: str = ""):
    """ready_check: optional async fn -> dict of dependency checks; any False
    value makes /ready return 503 (liveness /health stays trivial).
    department: this agent's key (the JWT audience; blank = accept any audience)."""
    from fastapi import FastAPI
    from a2a.server.request_handlers import DefaultRequestHandler
    from a2a.server.routes import (
        create_agent_card_routes, create_jsonrpc_routes, add_a2a_routes_to_fastapi,
    )

    app = FastAPI(title=card.name)
    req_handler = DefaultRequestHandler(
        agent_executor=make_executor(handler),
        task_store=_make_task_store(),
        agent_card=card,
    )
    add_a2a_routes_to_fastapi(
        app,
        agent_card_routes=create_agent_card_routes(card),
        jsonrpc_routes=create_jsonrpc_routes(req_handler, rpc_url="/"),
    )

    @app.middleware("http")
    async def _propagate_trace(request, call_next):
        # WHY: extract the W3C trace context the caller injected so this agent's
        # spans join the same trace — one trace_id across all four services.
        from shared.telemetry import use_incoming_context
        with use_incoming_context(request.headers):
            return await call_next(request)

    @app.middleware("http")
    async def _require_auth(request, call_next):
        # When AUTH_SECRET is set, the A2A RPC endpoint requires a valid signed JWT
        # minted for THIS audience (authentication), and the caller must be allowed
        # by ALLOWED_CALLERS (authorization -> 403, a known but unpermitted peer).
        # Health + the public Agent Card stay open (discovery). Added last so it
        # runs first — reject before doing any work.
        from shared.config import get_settings
        from shared.auth import verify_token, parse_policy, granted_scopes
        s = get_settings()
        secret = s.auth_secret
        if secret and request.method == "POST" and request.url.path == "/":
            from fastapi.responses import JSONResponse
            authz = request.headers.get("authorization", "")
            token = authz[7:].strip() if authz[:7].lower() == "bearer " else ""
            try:
                claims = verify_token(token, secret, audience=department or None)
            except Exception:
                return JSONResponse({"error": "unauthorized"}, status_code=401)
            skills = [sk.id for sk in card.skills]
            if granted_scopes(parse_policy(s.allowed_callers), claims.get("sub", ""), skills) is None:
                logger.warning("forbidden_caller", caller=claims.get("sub"), department=department)
                return JSONResponse({"error": "forbidden", "caller": claims.get("sub")},
                                    status_code=403)
        return await call_next(request)

    @app.get("/metrics")
    async def metrics():
        from fastapi.responses import PlainTextResponse
        from shared.metrics import render
        return PlainTextResponse(render(), media_type="text/plain; version=0.0.4")

    @app.get("/health")
    async def health():
        return {"status": "ok", "agent": card.name}

    @app.get("/ready")
    async def ready():
        # WHY liveness != readiness: /health says the process is up; /ready says
        # it can do work (Redis reachable when configured, peers discoverable...).
        from fastapi.responses import JSONResponse
        from shared.config import get_settings
        checks: dict = {}
        s = get_settings()
        if s.cache_backend == "redis" or s.task_store_backend == "redis":
            from shared.redis_util import redis_or_none
            checks["redis"] = redis_or_none(s.redis_url, timeout=0.5, feature="ready") is not None
        if ready_check is not None:
            try:
                checks.update(await ready_check())
            except Exception as e:  # noqa: BLE001
                checks["ready_check"] = False
                checks["error"] = str(e)
        ok = all(v for k, v in checks.items() if isinstance(v, bool))
        return JSONResponse({"status": "ready" if ok else "not_ready", "checks": checks},
                            status_code=200 if ok else 503)

    return app


# ---- A2A client call (a2a_mode=http) ----------------------------------------
async def call_peer_http(base_url: str, text: str, context_id: str,
                         on_event=None, caller: str = "front_desk",
                         audience: str = "", timeout: float | None = None) -> DelegationResult:
    """Send one message to a peer agent over real A2A and collapse the stream
    into a DelegationResult.

    The A2A response is a STREAM of lifecycle events (submitted -> working ->
    terminal, plus artifacts). We record the ordered states in `events` and, if
    `on_event` is given, fire it per event so a live consumer (the UI task board)
    can watch the task progress in real time.

    timeout: if the stream hasn't reached a terminal state in time, send
    tasks/cancel for the task we started (so the peer stops and the task is
    CANCELED on both sides, not orphaned in WORKING) and raise TimeoutError."""
    import asyncio
    import httpx
    from a2a.client.client_factory import create_client
    from a2a.client.client import ClientConfig
    from a2a.types import SendMessageRequest, Message, Role, CancelTaskRequest
    from a2a.helpers.proto_helpers import new_text_part, get_text_parts
    from shared.telemetry import inject_headers, span

    async def _inject_trace(request) -> None:
        # client half of trace propagation: stamp the current trace onto the request
        inject_headers(request.headers)
        # attach a signed JWT when auth is enabled; `sub` names the calling
        # department, `aud` the callee (a token for Billing is useless at Order).
        from shared.config import get_settings
        secret = get_settings().auth_secret
        if secret:
            from shared.auth import make_token
            request.headers["authorization"] = (
                f"Bearer {make_token(caller, secret, audience=audience)}")

    # Use our own httpx client so we can inject W3C trace headers on every A2A call.
    # WHY explicit timeouts: httpx defaults to a 5 s read timeout, which would abort
    # any specialist turn whose single Bedrock call takes longer (real turns do).
    # The overall budget is `timeout` (enforced below with wait_for); the read
    # timeout only needs to outlive it.
    read_timeout = (timeout + 10) if timeout else 120
    httpx_client = httpx.AsyncClient(
        event_hooks={"request": [_inject_trace]},
        timeout=httpx.Timeout(connect=5.0, read=read_timeout, write=10.0, pool=5.0))
    client = await create_client(
        base_url, ClientConfig(streaming=True, httpx_client=httpx_client))
    # WHY: carry context_id over the wire so a peer (e.g. Billing) can resume a
    # multi-turn negotiation. Without this the server starts a fresh context per
    # message and INPUT_REQUIRED can never be answered.
    msg = Message(message_id=uuid.uuid4().hex, role=Role.ROLE_USER,
                  parts=[new_text_part(text)])
    if context_id:
        msg.context_id = context_id
    req = SendMessageRequest(message=msg)

    from a2a.types import TaskState
    state_names = {
        TaskState.TASK_STATE_SUBMITTED: "submitted",
        TaskState.TASK_STATE_WORKING: "working",
        TaskState.TASK_STATE_COMPLETED: "completed",
        TaskState.TASK_STATE_INPUT_REQUIRED: "input_required",
        TaskState.TASK_STATE_REJECTED: "rejected",
        TaskState.TASK_STATE_FAILED: "failed",
        TaskState.TASK_STATE_CANCELED: "canceled",
        TaskState.TASK_STATE_AUTH_REQUIRED: "auth_required",
    }
    terminal = {"completed", "input_required", "rejected", "failed",
                "canceled", "auth_required"}

    state, last_text, artifact, events, task_id = "failed", "", None, [], ""

    def _emit(event: dict) -> None:
        if "state" in event:
            events.append(event["state"])
        if on_event:
            on_event(event)

    def _apply_status(status) -> None:
        nonlocal state, last_text
        from shared.metrics import inc
        inc("supportmesh_a2a_events_total", peer=base_url, state=state_names.get(status.state, "?"))
        name = state_names.get(status.state)
        if not name:
            return
        if name in terminal:
            state = name
        if status.HasField("message"):
            parts = get_text_parts(status.message.parts)
            if parts:
                last_text = parts[-1]
        _emit({"state": name, "text": last_text})

    def _apply_artifact(parts) -> None:
        nonlocal artifact
        txt = get_text_parts(parts)
        if txt:
            try:
                artifact = json.loads(txt[0])
            except Exception:
                artifact = {"text": txt[0]}
            _emit({"artifact": artifact})

    # WHY: the server streams a sequence of StreamResponse events (a oneof of
    # status_update / artifact_update / task / message). v1 only inspected `task`,
    # so it parsed nothing from a real stream. Handle every variant + record order.
    async def _consume() -> None:
        nonlocal last_text, task_id
        async for resp in client.send_message(req):
            which = resp.WhichOneof("payload")
            if which == "status_update":
                task_id = task_id or resp.status_update.task_id
                _apply_status(resp.status_update.status)
            elif which == "artifact_update":
                task_id = task_id or resp.artifact_update.task_id
                _apply_artifact(resp.artifact_update.artifact.parts)
            elif which == "task":
                task_id = task_id or resp.task.id
                if resp.task.HasField("status"):
                    _apply_status(resp.task.status)
                for art in resp.task.artifacts:
                    _apply_artifact(art.parts)
            elif which == "message":
                parts = get_text_parts(resp.message.parts)
                if parts:
                    last_text = parts[-1]

    try:
        with span("a2a.call", peer=base_url):
            try:
                await asyncio.wait_for(_consume(), timeout=timeout)
            except TimeoutError:
                # WHY cancel: a timed-out peer would otherwise keep working (and
                # spending) on a task nobody is waiting for. tasks/cancel is the
                # protocol's own way to say "stop"; best-effort, then re-raise.
                if task_id:
                    try:
                        await asyncio.wait_for(
                            client.cancel_task(CancelTaskRequest(id=task_id)), timeout=5)
                        _emit({"state": "canceled", "text": ""})
                        logger.info("peer_task_canceled", peer=base_url, task_id=task_id)
                    except Exception as exc:  # noqa: BLE001 - best effort
                        logger.warning("peer_cancel_failed", peer=base_url, error=str(exc))
                raise
    finally:
        await httpx_client.aclose()

    return DelegationResult(agent=base_url, state=state, text=last_text,
                            artifact=artifact, events=events)
