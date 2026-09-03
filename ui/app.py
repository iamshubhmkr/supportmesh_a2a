"""SupportMesh demo UI: a chat plus a live 'A2A task board' showing which
specialist agents Front Desk delegated to each turn and how each task ended.

Runs two ways:
  * locally (inproc): imports handle_customer and calls it directly.
  * in docker (http): set FRONT_DESK_URL and it POSTs to Front Desk's /chat.
"""
from __future__ import annotations

import asyncio
import os
import uuid

import streamlit as st

FRONT_DESK_URL = os.getenv("FRONT_DESK_URL", "")
BILLING_URL = os.getenv("BILLING_URL", "http://billing:8002")

st.set_page_config(page_title="SupportMesh", page_icon="🛟", layout="wide")
st.title("🛟 SupportMesh — multi-agent customer support")
st.caption("Front Desk discovers and orchestrates Billing, Order and Knowledge agents over the A2A protocol.")

if "ctx" not in st.session_state:
    st.session_state.ctx = f"ui-{uuid.uuid4().hex[:8]}"
if "history" not in st.session_state:
    st.session_state.history = []          # [(role, text)]
if "board" not in st.session_state:
    st.session_state.board = []            # [{turn, departments, results, waiting_on}]


def _ask(text: str) -> dict:
    if FRONT_DESK_URL:
        return _ask_stream(text)
    # local inproc
    import agents.front_desk.main  # noqa: F401
    from agents.front_desk.agent import handle_customer
    with st.spinner("Front Desk is coordinating the team…"):
        return asyncio.run(handle_customer(text, st.session_state.ctx))


def _ask_stream(text: str) -> dict:
    """Consume Front Desk's SSE endpoint: every delegation lifecycle event renders
    the moment it happens (submitted -> working -> completed over real A2A), then
    the final reply arrives in the `done` event."""
    import json

    import httpx

    final: dict = {}
    with st.status("Front Desk is coordinating the team…", expanded=True) as status:
        with httpx.stream(
            "POST", f"{FRONT_DESK_URL}/chat/stream",
            json={"text": text, "context_id": st.session_state.ctx}, timeout=120,
        ) as r:
            event = None
            for line in r.iter_lines():
                if line.startswith("event: "):
                    event = line[len("event: "):].strip()
                elif line.startswith("data: "):
                    data = json.loads(line[len("data: "):])
                    if event == "done":
                        final = data
                    elif "state" in data:
                        detail = f" · {data['text']}" if data["state"] == "working" and data.get("text") else ""
                        st.write(f"`{data.get('agent', '?')}` → {data['state']}{detail}")
        status.update(label="Resolved" if not final.get("waiting_on")
                      else "Waiting on more info from you", state="complete")
    return final


chat_col, board_col = st.columns([3, 2])

with chat_col:
    for role, text in st.session_state.history:
        with st.chat_message(role):
            st.write(text)

    if prompt := st.chat_input("Describe your issue (try: 'I was charged twice for order #4521 and it still hasn't shipped')"):
        st.session_state.history.append(("user", prompt))
        with st.chat_message("user"):
            st.write(prompt)
        out = _ask(prompt)
        reply = out.get("reply", "(no reply)")
        st.session_state.history.append(("assistant", reply))
        with st.chat_message("assistant"):
            st.write(reply)
        st.session_state.board.append({
            "turn": len(st.session_state.board) + 1,
            "plan": out.get("plan", []),
            "departments": out.get("departments", []),
            "results": out.get("results", []),
            "waiting_on": out.get("waiting_on"),
        })

with board_col:
    st.subheader("A2A task board")
    if not st.session_state.board:
        st.info("Delegations will appear here as Front Desk fans out to specialists.")
    badge = {"completed": "✅", "input_required": "⏸️", "failed": "❌", "rejected": "🚫"}
    for entry in reversed(st.session_state.board):
        with st.container(border=True):
            st.markdown(f"**Turn {entry['turn']}** · routed to: "
                        f"{', '.join(entry['departments']) or '—'}")
            # the planner's typed plan: which steps waited on another's result
            for step in entry.get("plan") or []:
                deps = f" (after {', '.join(step['depends_on'])})" if step.get("depends_on") else ""
                st.caption(f"plan → {step['department']}{deps}: {step['request'][:80]}")
            for r in entry["results"]:
                st.markdown(f"{badge.get(r.get('state'), '•')} **{r.get('agent')}** — "
                            f"{r.get('state')}")
                # the real A2A lifecycle this task streamed through (http mode)
                events = r.get("events") or []
                if events:
                    st.caption("lifecycle: " + " → ".join(events))
                if r.get("artifact"):
                    st.json(r["artifact"], expanded=False)
            if entry["waiting_on"]:
                st.warning(f"Waiting on **{entry['waiting_on']}** for more info.")

def _approvals() -> dict:
    """Pending Finance approvals (operator console), in either run mode."""
    if FRONT_DESK_URL:
        import httpx
        try:
            return httpx.get(f"{BILLING_URL}/approvals", timeout=5).json().get("pending", {})
        except Exception:  # noqa: BLE001 - console is best-effort
            return {}
    from agents.billing.agent import pending_approvals
    return pending_approvals()


def _decide(ctx: str, approved: bool) -> None:
    if FRONT_DESK_URL:
        import httpx
        httpx.post(f"{BILLING_URL}/approvals/{ctx}",
                   json={"approved": approved, "by": "finance-ui"}, timeout=30)
    else:
        from agents.billing.agent import resolve_approval
        asyncio.run(resolve_approval(ctx, approved, by="finance-ui"))


with st.sidebar:
    st.header("Finance operator console")
    st.caption("Refunds above the approval threshold pause here (a second human in the loop).")
    pending = _approvals()
    if not pending:
        st.write("No refunds awaiting approval.")
    for ctx, item in pending.items():
        with st.container(border=True):
            st.markdown(f"**{ctx}** — {item.get('question', '')}")
            c1, c2 = st.columns(2)
            if c1.button("Approve", key=f"ok-{ctx}"):
                _decide(ctx, True)
                st.rerun()
            if c2.button("Reject", key=f"no-{ctx}"):
                _decide(ctx, False)
                st.rerun()

    st.header("Session")
    st.code(st.session_state.ctx, language=None)
    st.write("Mode:", "HTTP (docker mesh)" if FRONT_DESK_URL else "in-process")
    if st.button("Reset conversation"):
        for k in ("ctx", "history", "board"):
            st.session_state.pop(k, None)
        st.rerun()
