# Coding Standards
- Python 3.11+, full type hints, pydantic v2 models for all payloads.
- Async-first: no blocking I/O inside A2A handlers or LangGraph nodes.
- Config via pydantic-settings env vars only; keep .env.example current; never commit credentials.
- structlog JSON logging; every log line includes agent, task_id, trace_id.
- Comments explain WHY not WHAT. Use "# WHY:" and "# INTERVIEW NOTE:" markers.
- Conventional commits per logical step: feat(billing): ..., test(front-desk): ...
- Tests per phase: markers unit (mocked boto3, zero LLM spend), integration (compose infra), e2e (live, explicit).
