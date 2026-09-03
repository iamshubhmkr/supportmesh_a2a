---
description: Full health check of the mesh — run before claiming any change complete
---
1. `.venv/bin/ruff check .` must pass; `PYTHONPATH=. pytest -q` must be green (zero Bedrock spend); `PYTHONPATH=. python evals/run_e2e.py` must pass (routing, resolution, trajectories, retrieval).
2. `docker compose up -d redis jaeger billing-mcp order-mcp knowledge billing order front_desk ui` (if host port 6379 is taken, add an override with `services.redis.ports: !override []`). Wait for health; report each service's /health, /ready and /.well-known/agent-card.json.
3. Send the flagship turn to `POST localhost:8001/chat` (context_id fresh) and assert waiting_on == billing and the reply contains Order's status; send "4242" and assert resolved with a refund. Check /approvals is empty and /metrics renders.
4. Query Jaeger (`localhost:16686/api/services`) and confirm all four agents; check Redis `costs:*` keys exist.
5. `docker compose down -v`. Report: lint / tests / harness / services healthy / wire flagship / spend this session / any drift between docs/ (the eight files), README and reality — flag it, don't silently fix.
