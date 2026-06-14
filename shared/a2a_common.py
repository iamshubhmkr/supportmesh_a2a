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
from typing import Awaitable, Callable

from shared.schemas import DelegationResult

# A handler turns a customer/peer message into a DelegationResult.
Handler = Callable[[str, str], Awaitable[DelegationResult]]

# ---- in-process peer registry (a2a_mode=inproc) -----------------------------
_REGISTRY: dict[str, Handler] = {}


def register_peer(name: str, handler: Handler) -> None:
    _REGISTRY[name] = handler


def get_peer(name: str) -> Handler | None:
    return _REGISTRY.get(name)


def clear_registry() -> None:
    _REGISTRY.clear()


# ---- Agent Card construction (a2a-sdk 1.1.0, protobuf) ----------------------
def build_card(name: str, description: str, url: str, skills: list[dict],
               version: str = "1.0.0"):
    """skills = [{"id","name","description","tags":[...]}]."""
    from a2a.types import AgentCard, AgentSkill, AgentCapabilities

    return AgentCard(
        name=name,
        description=description,
        version=version,
        capabilities=AgentCapabilities(streaming=True, push_notifications=False),
        default_input_modes=["text/plain"],
        default_output_modes=["text/plain", "application/json"],
        skills=[
            AgentSkill(id=s["id"], name=s["name"], description=s["description"],
                       tags=s.get("tags", []))
            for s in skills
        ],
    )


# ---- Generic executor: wraps a Handler, emits A2A lifecycle events ----------
def make_executor(handler: Handler):
    """Build an AgentExecutor whose execute() drives the task lifecycle from a
    plain async Handler. INPUT_REQUIRED is signalled by the handler returning
    state='input_required'."""
    from a2a.server.agent_execution import AgentExecutor, RequestContext
    from a2a.server.events import EventQueue
    from a2a.server.tasks import TaskUpdater
    from a2a.helpers.proto_helpers import new_text_part

    class _Exec(AgentExecutor):
        async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
            up = TaskUpdater(event_queue, context.task_id, context.context_id)
            await up.start_work()
            text = context.get_user_input()
            result = await handler(text, context.context_id or "")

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
            up = TaskUpdater(event_queue, context.task_id, context.context_id)
            await up.cancel()

    return _Exec()


# ---- FastAPI app hosting card + A2A routes + /health ------------------------
def make_app(card, handler: Handler):
    from fastapi import FastAPI
    from a2a.server.request_handlers import DefaultRequestHandler
    from a2a.server.tasks.inmemory_task_store import InMemoryTaskStore
    from a2a.server.routes import (
        create_agent_card_routes, create_jsonrpc_routes, add_a2a_routes_to_fastapi,
    )

    app = FastAPI(title=card.name)
    req_handler = DefaultRequestHandler(
        agent_executor=make_executor(handler),
        task_store=InMemoryTaskStore(),
        agent_card=card,
    )
    add_a2a_routes_to_fastapi(
        app,
        agent_card_routes=create_agent_card_routes(card),
        jsonrpc_routes=create_jsonrpc_routes(req_handler, rpc_url="/"),
    )

    @app.get("/health")
    async def health():
        return {"status": "ok", "agent": card.name}

    return app


# ---- A2A client call (a2a_mode=http) ----------------------------------------
async def call_peer_http(base_url: str, text: str, context_id: str) -> DelegationResult:
    """Send one message to a peer agent over real A2A and collapse the stream
    into a DelegationResult."""
    from a2a.client.client_factory import create_client
    from a2a.client.client import ClientConfig
    from a2a.types import SendMessageRequest, Message, Role
    from a2a.helpers.proto_helpers import new_text_part, get_text_parts

    client = await create_client(base_url, ClientConfig(streaming=True))
    req = SendMessageRequest(
        message=Message(role=Role.ROLE_USER, parts=[new_text_part(text)])
    )

    state, last_text, artifact = "failed", "", None
    async for resp in await client.send_message(req):
        # StreamResponse aggregates task/status/artifact updates; inspect fields.
        task = getattr(resp, "task", None)
        if task is not None and task.HasField("status"):
            from a2a.types import TaskState
            st = task.status.state
            mapping = {
                TaskState.TASK_STATE_COMPLETED: "completed",
                TaskState.TASK_STATE_INPUT_REQUIRED: "input_required",
                TaskState.TASK_STATE_REJECTED: "rejected",
                TaskState.TASK_STATE_FAILED: "failed",
            }
            state = mapping.get(st, state)
            if task.status.HasField("message"):
                parts = get_text_parts(task.status.message.parts)
                if parts:
                    last_text = parts[-1]
            for art in task.artifacts:
                txt = get_text_parts(art.parts)
                if txt:
                    try:
                        artifact = json.loads(txt[0])
                    except Exception:
                        artifact = {"text": txt[0]}
    return DelegationResult(agent=base_url, state=state, text=last_text, artifact=artifact)
