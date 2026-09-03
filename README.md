# SupportMesh

A customer-support system built as **four independent AI agents** that
collaborate over the open **A2A** protocol, each using **MCP** for its own tools,
with AWS Bedrock (Claude) as the only paid component.

```
customer ──► Front Desk ──A2A──► Billing  ──MCP──► payments tools (own container)
             (plans, delegates, merges)   Order    ──MCP──► order tools (own container)
                                          Knowledge ──────► policy docs (RAG)
```

**The example it is built around:** a customer writes *"I was charged twice for
order #4521 and it still hasn't shipped."* Front Desk asks Billing and Order in
parallel. Order reports the package is packed. Billing finds the duplicate charge
and pauses to ask for the card's last four digits. The customer answers, Billing
refunds once, and Front Desk writes one combined reply. Above a threshold, a
Finance operator must also approve from a console.

## What it demonstrates

- **Multi-agent collaboration, not orchestration:** separate services, no shared
  memory, discovery through Agent Cards, contact only over A2A.
- **Agents that decide:** the model plans which departments to involve, discovers
  its tools over MCP, chooses which to call, and reports when it is done. Guards
  sit between decision and action for anything dangerous.
- **Human in the loop, twice:** customer verification and operator approval as
  durable pauses that survive a container restart.
- **Agentic RAG:** hybrid retrieval, a relevance grader, one query rewrite, honest
  abstention, citations, a semantic cache.
- **Cost and robustness in code:** one door for every model call, a budget
  breaker, three kinds of cache, token budgets, throttling fallback, timeouts,
  retries only where safe, circuit breaker, cancellation over the wire.
- **Security and observability:** JWT with audience and an allow-list, PII
  redaction, injection containment, one trace id across all services, JSON logs,
  a metrics endpoint, readiness checks.
- **Proof:** 104 tests, a 16-scenario harness with tool-trajectory checks and
  retrieval metrics at zero cost, CI that boots the real mesh, and a deploy kit
  for AWS ECS Fargate.

## Run it

```bash
make install && make seed
make test && make itest     # offline, zero spend
make e2e                    # the scenario harness
docker compose up --build   # the whole mesh; UI at http://localhost:8501
```

No credentials are needed for any of the above. Set `LLM_PROVIDER=bedrock` with
AWS credentials to use real Claude; see the runbook for the cloud deploy.

## Where to read more

- `docs/` holds the study notebooks, numbered in reading order, from concepts to
  a code walkthrough, production hardening, observability, evaluation and interview
  preparation. Start with `docs/00_INDEX.ipynb`.
- `PROJECT_BIBLE.ipynb` explains why every piece exists. `ROADMAP.ipynb` records
  how it was built.
- `deploy/RUNBOOK.ipynb` deploys it to AWS on demand; `deploy/README.ipynb` has
  the concepts; `.github/workflows/deploy.yml` is the OIDC-based CI/CD pipeline.
- `CLAUDE.md` and `.claude/` are the Claude Code setup used to build it; the
  playbook for reusing that setup is `docs/09_CLAUDE_CODE_PLAYBOOK.ipynb`.

## Layout

```
agents/     front_desk · billing · order · knowledge   (each: agent, card, main; MCP servers for billing/order)
shared/     llm_client · tool_agent · a2a_common · mcp_client · checkpoint · costs · auth · guardrails · metrics · telemetry
evals/      scenario harness · retrieval golden set · RAGAS
tests/      unit · integration
data/       seed SQL · policy docs
deploy/     ECS Fargate task definitions · IAM · runbook
ui/         Streamlit chat, task board, operator console
```
