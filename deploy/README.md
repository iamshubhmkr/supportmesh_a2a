# Deploying SupportMesh to AWS (ECS Fargate)

> These are **artifacts + a guide**, not a standing deployment. Running them costs
> money (Fargate tasks, NAT, ElastiCache), so this repo's default is local
> `docker compose`. Use this when you want to see the mesh in the cloud — and to
> show you understand how it would run there. **No Kubernetes** (scope rule); ECS
> Fargate keeps it serverless and small.

## The mental model (clear this up first)

**You do not "deploy to Bedrock."** Bedrock is *managed model inference* — an API
your containers call. What you deploy is **the four agent containers**; they call
Bedrock over the network using the task's IAM role (no static keys). So:

```
        deploy THIS                          call THIS (managed)
  ┌───────────────────────┐                 ┌──────────────────┐
  │ ECS Fargate service   │  bedrock:Converse│  AWS Bedrock     │
  │  front_desk / billing │ ───────────────▶ │  Claude Haiku    │
  │  order / knowledge     │   (task role)   │  Claude Sonnet   │
  └───────────────────────┘                 └──────────────────┘
```

Everything else from the local stack maps to a managed/free-tier AWS piece:

| Local (compose)        | AWS                                             |
|------------------------|-------------------------------------------------|
| agent containers       | **ECS Fargate** services (one per agent)        |
| `billing:8002` DNS     | **AWS Cloud Map** service discovery (`*.supportmesh.local`) |
| Redis container        | **ElastiCache for Redis** (or a Redis Fargate task for a cheap demo) |
| Bedrock (Converse)     | **Bedrock** — reached via the task role, not keys |
| `.env` secrets         | **Secrets Manager** → injected as container `secrets` |
| Jaeger / Langfuse      | self-host on Fargate, or AWS X-Ray / managed OTel |
| SQLite seed            | seeded at container start (entrypoint) onto the task's ephemeral disk; a real system would use RDS/Aurora per department |

## Architecture on AWS

- One **ECS service per agent** in a private subnet, `networkMode=awsvpc`.
- **Cloud Map** namespace `supportmesh.local` so Front Desk reaches peers by DNS:
  `BILLING_URL=http://billing.supportmesh.local:8002`, etc. (this is what
  `EXTRA_PEERS`/`*_URL` are for — discovery is config-driven, no code change).
- **Task role** carries `bedrock:Converse` permission (`deploy/iam/bedrock-invoke-policy.json`).
  **Execution role** pulls the image + secrets and writes logs.
- **Secrets Manager** holds `AUTH_SECRET` (per-department JWT) and any Langfuse keys;
  injected via the container `secrets` block — never baked into the image or env file.
- **CloudWatch Logs** via the `awslogs` driver (structlog already emits JSON).
- Outbound to Bedrock needs a **NAT gateway** (or a Bedrock VPC endpoint to avoid NAT cost).

## Files

- `iam/bedrock-invoke-policy.json` — least-privilege policy for the **task role**:
  only `Converse`/`InvokeModel` on the two Claude models (+ their cross-region
  inference profiles). Note the cross-region profiles (`us.anthropic.*`) require
  permission on BOTH the inference-profile ARN and the underlying foundation-model
  ARNs in the regions the profile routes to.
- `iam/ecs-task-trust-policy.json` — trust policy so ECS tasks can assume the roles.
- `ecs/taskdef-front-desk.json` — Fargate task def for the **client** agent (peer
  URLs via Cloud Map; needs Bedrock for classify/synthesize).
- `ecs/taskdef-billing.json` — Fargate task def for a **specialist** (Bedrock task
  role + `AUTH_SECRET` from Secrets Manager + the seed entrypoint). `order` and
  `knowledge` follow the same shape (knowledge needs no DB and adds the RAG deps).

## Steps (sketch — fill in `<ACCOUNT>`, `<REGION>`, subnet/SG ids)

```bash
# 1. roles
aws iam create-role --role-name supportmesh-task \
  --assume-role-policy-document file://deploy/iam/ecs-task-trust-policy.json
aws iam put-role-policy --role-name supportmesh-task \
  --policy-name bedrock-invoke --policy-document file://deploy/iam/bedrock-invoke-policy.json

# 2. push images to ECR (one repo per agent), then register task defs
aws ecs register-task-definition --cli-input-json file://deploy/ecs/taskdef-billing.json
aws ecs register-task-definition --cli-input-json file://deploy/ecs/taskdef-front-desk.json

# 3. Cloud Map namespace + an ECS service per agent (with serviceRegistries) so
#    billing.supportmesh.local resolves. Front Desk's *_URL env points at those.
```

## Cost & security notes

- **Cost:** Bedrock is the only metered call (the budget breaker still applies).
  Fargate + NAT + ElastiCache are the AWS line items — tear the stack down after a
  demo. A Bedrock VPC endpoint removes the NAT cost.
- **Security:** no static AWS keys anywhere — the task role is the credential. JWT
  `AUTH_SECRET` and Langfuse keys come from Secrets Manager. Agents run in private
  subnets; only the UI (or an ALB in front of Front Desk) is public.
- **State (two different kinds — don't conflate them):**
  1. *Mesh state* (A2A tasks, Front Desk pause memory, Billing interrupt
     checkpoints, cost counters, L1 cache) already lives in **Redis** behind two
     env knobs — `TASK_STORE_BACKEND=redis` + `CACHE_BACKEND=redis` pointed at
     ElastiCache. This is the state that matters for the flagship demo: a Fargate
     task getting replaced mid-negotiation resumes cleanly.
  2. *Business data* (the orders/payments SQLite) is demo seed data — the task
     defs reseed it onto ephemeral disk at container start, which is the right
     default (each demo starts clean, $0). If you want writes (refunds) to
     survive task replacement, mount an **EFS volume** for the `.db` file — a
     task-def change, no code change. **RDS/Aurora is deliberately out of scope**
     (CLAUDE.md scope rule: no Postgres) — it would also mean real code changes
     (SQLite driver → SQL engine per department). Say it as the production path;
     don't build it for this portfolio.
