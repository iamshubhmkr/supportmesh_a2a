---
description: Do the next chunk of work properly — plan, verify SDK facts, implement with tests, prove it, sync docs, stop
---
Read CLAUDE.md, ROADMAP.ipynb (current status) and the relevant docs/ file. Then:
1. Restate the chunk's exit criteria as a checklist. If the request is ambiguous in a way that changes the work, ask once; otherwise state assumptions and proceed.
2. Plan the minimal file changes. Flag any a2a-sdk / mcp / langgraph API uncertainty and resolve it by reading installed source first (use the sdk-scout subagent).
3. Implement with tests alongside (unit always; integration if a service boundary, protocol path or durability changed). Keep everything runnable at zero Bedrock spend.
4. Run `ruff check .`, `pytest -q`, and `python evals/run_e2e.py`. Fix until green. If the wire path changed, run /verify.
5. Verify every exit criterion explicitly; show evidence (command output), never assertions.
6. Sync docs: update the affected docs/ files, README "What's built", ROADMAP status, .env.example, and PROJECT_BIBLE §13 counts.
7. Stage the changes and propose a conventional-commit message. Do NOT commit unless asked. Do NOT start the next chunk.
