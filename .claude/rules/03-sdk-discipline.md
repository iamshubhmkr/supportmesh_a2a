# SDK Discipline (a2a-sdk 1.1.0 / mcp 1.27.2 — PINNED)
- NEVER invent SDK APIs from memory or blog posts. Most A2A tutorials target 0.x and are WRONG for 1.x.
- Verified 1.1.0 facts: protobuf-based types; server = AgentExecutor (execute/cancel) + DefaultRequestHandler mounted via a2a.server.routes.add_a2a_routes_to_fastapi; client = a2a.client.ClientFactory + ClientConfig; A2AStarletteApplication no longer exists.
- Task states: TASK_STATE_{SUBMITTED, WORKING, INPUT_REQUIRED, COMPLETED, FAILED, CANCELED, REJECTED, AUTH_REQUIRED}.
- When uncertain: read the installed package source (pip show -f a2a-sdk; open the module) BEFORE writing code. Same for mcp.
- Keep protocol touchpoints in thin adapter modules (card.py, a2a_client.py) so SDK churn touches one file per agent.
