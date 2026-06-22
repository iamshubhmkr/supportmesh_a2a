---
description: Full health check of the mesh — run before claiming any phase complete
---
1. docker compose up -d; wait for health checks; report each service's /health and /.well-known/agent-card.json status.
2. make test → must be green with zero Bedrock spend (verify via make costs delta).
3. If past P2: run the cheapest scenario from evals/scenarios.yaml live and show the Jaeger trace ID + cost delta.
4. Report: services healthy / tests green / spend this session / any drift between CLAUDE.md and reality (flag, don't silently fix).
