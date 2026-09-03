# Coding Standards
- Python 3.11+ (the Docker images are 3.11 — no 3.12-only syntax), full type hints, pydantic v2 models for all payloads.
- Async-first: no blocking I/O on the event loop inside A2A handlers or graph nodes; use to_thread / a worker loop / sync LangGraph nodes under ainvoke.
- Config via pydantic-settings env vars only; keep .env.example current; never commit credentials.
- structlog JSON logging (LOG_FORMAT=json); every log line carries agent, trace_id, span_id (configure_logging does this).
- Comments explain WHY not WHAT. Use "# WHY:" and "# INTERVIEW NOTE:" markers.
- Lint with ruff (pyproject.toml: E, F, B, UP); CI fails on lint errors.
- Conventional commits per logical step: feat(billing): ..., test(front-desk): ...
- Tests per change: unit (mocked boto3, zero spend), integration (real in-process + HTTP A2A, MCP stdio/http, fakeredis), e2e (explicit, live). Every guardrail needs a test that proves it fires.
- Docs are deliverables: after a behaviour change, update docs/ (the eight numbered files) and README; the docs-sync agent helps.
