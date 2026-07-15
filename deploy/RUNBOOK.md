# SupportMesh — AWS Deployment Runbook (ECS Fargate)

> **The step-by-step you can follow without any other context.** Every command is
> copy-pasteable in order. Read the cost box first, do Phase 0 before touching
> the cloud, and ALWAYS finish with Phase 9 (teardown).
>
> Companion: `deploy/README.md` (the concepts / mental model). This file is the
> commands.

---

## Cost box (read me first)

| Item | Cost while the stack is up |
|---|---|
| 6 Fargate tasks (0.25 vCPU / 0.5 GB each) | ≈ **$0.07–0.09 / hour** total |
| NAT gateway | **$0 — we don't create one** (public subnets + public IPs instead) |
| ALB / ElastiCache / Aurora | **$0 — not used** (Redis runs as a Fargate task) |
| ECR storage | pennies (≈ 5 images × ~200 MB) |
| CloudWatch Logs | pennies at demo volume |
| Bedrock | per conversation, cents — the in-code budget breaker caps each conversation at `MAX_SESSION_USD` (default $1) |

**An afternoon demo (~3 h) ≈ well under $1 of infrastructure + cents of Bedrock.**
The bill only stays small if you tear down (Phase 9). Nothing here is meant to
run overnight.

---

## Prerequisites

- An AWS account where you have admin (or IAM+ECS+ECR+VPC+Logs+SecretsManager) rights.
- **AWS CLI v2** installed and configured: `aws configure` (access key, secret, region).
- **Docker Desktop** running.
- This repo checked out; all commands below run **from the repo root**.

**Region:** use **`us-east-1`**. The default model IDs are `us.anthropic.*`
cross-region inference profiles, which route within US regions. If you must use
another region, you also need to override `MODEL_FAST` / `MODEL_REASON` in the
task defs with model IDs available there.

---

## Phase 0 — Prove the paid path locally (do NOT skip)

Never debug Bedrock access and ECS networking at the same time. Verify the
Bedrock half on your laptop first; after this phase, any cloud failure is
infrastructure, not code or model access.

### 0.1 Enable Bedrock model access (console, one-time)

1. AWS Console → **Amazon Bedrock** → left nav → **Model access**
   (us-east-1).
2. Request/enable access to ALL THREE:
   - **Anthropic → Claude 3.5 Haiku**
   - **Anthropic → Claude Sonnet 4**
   - **Amazon → Titan Text Embeddings V2**
3. Anthropic models may ask for a short use-case form; approval is usually
   minutes. Status must read **Access granted** before continuing.

### 0.2 One live smoke call

```bash
make smoke        # one Converse call; prints the reply + records cost
```

Expected: a short model reply and a nonzero cost line. If you get
`AccessDeniedException` → step 0.1 isn't granted in this region.
`ExpiredTokenException` / `NoCredentialsError` → `aws configure`.

### 0.3 Full mesh locally against real Bedrock

```bash
cp .env.example .env
# edit .env: set  LLM_PROVIDER=bedrock   (leave the rest as-is)
docker compose up --build
```

Then in the UI at http://localhost:8501 run the flagship:
*"I was charged twice for order #4521 and it still hasn't shipped."* →
answer the card question with **4242** → you should get one merged reply
(refund + shipping status) with a `cost_usd` on the turn.

Verify the money trail and shut down:

```bash
make costs            # per-agent spend — must show real cents now
docker compose down -v
```

✅ **Phase 0 exit:** flagship resolves locally on live Bedrock; `make costs`
shows spend. Only now touch the cloud.

---

## Phase 1 — Shell variables (start of every session)

Every later command uses these. Re-export them if you open a new terminal.

```bash
export REGION=us-east-1
export ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
export MYIP=$(curl -s https://checkip.amazonaws.com)/32
echo "account=$ACCOUNT region=$REGION myip=$MYIP"
```

---

## Phase 2 — IAM roles (one-time)

Two roles: the **task role** is what the *running code* uses (Bedrock); the
**execution role** is what *ECS itself* uses (pull image, read secret, write logs).

```bash
# task role: the agents' Bedrock permission (least-privilege, in-repo policy)
sed "s/<ACCOUNT>/$ACCOUNT/g" deploy/iam/bedrock-invoke-policy.json > /tmp/bedrock-policy.json
aws iam create-role --role-name supportmesh-task \
  --assume-role-policy-document file://deploy/iam/ecs-task-trust-policy.json
aws iam put-role-policy --role-name supportmesh-task \
  --policy-name bedrock-invoke --policy-document file:///tmp/bedrock-policy.json

# execution role: pull from ECR + CloudWatch Logs + read the auth secret
aws iam create-role --role-name supportmesh-execution \
  --assume-role-policy-document file://deploy/iam/ecs-task-trust-policy.json
aws iam attach-role-policy --role-name supportmesh-execution \
  --policy-arn arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy
```

(The secret-read permission is added in Phase 5 once the secret ARN exists.)

---

## Phase 3 — Build & push images to ECR

> **Apple Silicon warning:** a plain `docker build` on an M-series Mac produces
> ARM images, and these task defs run Fargate's default **X86_64** — the task
> would die with `exec format error`. The commands below build
> `--platform linux/amd64` explicitly. (Alternative: add
> `"runtimePlatform": {"cpuArchitecture": "ARM64", "operatingSystem": "LINUX"}`
> to every task def and build natively — ARM Fargate is ~20% cheaper — but
> pick ONE approach and stay consistent.)

```bash
aws ecr get-login-password --region $REGION \
  | docker login --username AWS --password-stdin $ACCOUNT.dkr.ecr.$REGION.amazonaws.com

for svc in front_desk billing order knowledge ui; do
  aws ecr create-repository --repository-name supportmesh-$svc --region $REGION || true
  if [ "$svc" = "ui" ]; then DF=ui/Dockerfile; else DF=agents/$svc/Dockerfile; fi
  docker build --platform linux/amd64 -f $DF \
    -t $ACCOUNT.dkr.ecr.$REGION.amazonaws.com/supportmesh-$svc:latest .
  docker push $ACCOUNT.dkr.ecr.$REGION.amazonaws.com/supportmesh-$svc:latest
done
```

✅ **Exit:** `aws ecr describe-repositories --query 'repositories[].repositoryName'`
lists all five `supportmesh-*` repos.

---

## Phase 4 — Network (default VPC, no NAT)

We deliberately use the **default VPC's public subnets with public IPs**: tasks
reach Bedrock/ECR directly over the internet gateway, so there's **no NAT
gateway bill**. The security group is the fence: peers talk to each other, only
YOUR IP can reach the UI and Front Desk. (Private subnets + VPC endpoints is
the production posture — see deploy/README.md — but costs more and adds steps.)

```bash
export VPC_ID=$(aws ec2 describe-vpcs --filters Name=is-default,Values=true \
  --query 'Vpcs[0].VpcId' --output text)
export SUBNETS=$(aws ec2 describe-subnets --filters Name=vpc-id,Values=$VPC_ID \
  --query 'Subnets[0:2].SubnetId' --output text | tr '\t' ',')
echo "vpc=$VPC_ID subnets=$SUBNETS"

export SG_ID=$(aws ec2 create-security-group --group-name supportmesh-sg \
  --description "SupportMesh demo" --vpc-id $VPC_ID --query GroupId --output text)

# peers may talk to each other on any port (self-referencing rule)
aws ec2 authorize-security-group-ingress --group-id $SG_ID \
  --protocol tcp --port 0-65535 --source-group $SG_ID
# only you: the Streamlit UI and Front Desk's card/chat endpoints
aws ec2 authorize-security-group-ingress --group-id $SG_ID \
  --protocol tcp --port 8501 --cidr $MYIP
aws ec2 authorize-security-group-ingress --group-id $SG_ID \
  --protocol tcp --port 8001 --cidr $MYIP
```

---

## Phase 5 — Secrets Manager (the per-department JWT secret)

```bash
export AUTH_SECRET_ARN=$(aws secretsmanager create-secret \
  --name supportmesh/auth_secret \
  --secret-string "$(openssl rand -hex 32)" \
  --query ARN --output text)
echo $AUTH_SECRET_ARN

# let the EXECUTION role read it (ECS injects it at container start)
cat > /tmp/secret-read.json <<EOF
{ "Version": "2012-10-17", "Statement": [ {
    "Effect": "Allow", "Action": "secretsmanager:GetSecretValue",
    "Resource": "$AUTH_SECRET_ARN" } ] }
EOF
aws iam put-role-policy --role-name supportmesh-execution \
  --policy-name read-auth-secret --policy-document file:///tmp/secret-read.json
```

With this secret set, every cross-agent A2A call carries a signed JWT and the
Agent Cards declare the bearer-JWT requirement — the auth story is live in the
cloud demo.

---

## Phase 6 — Cloud Map (service discovery: the `*.supportmesh.local` names)

The peer URLs baked into the task defs (`http://billing.supportmesh.local:8002`
etc.) resolve via a private DNS namespace. Create it and one service per name:

```bash
OP=$(aws servicediscovery create-private-dns-namespace \
  --name supportmesh.local --vpc $VPC_ID --query OperationId --output text)
# wait until SUCCESS (namespace creation is async, ~30s)
aws servicediscovery get-operation --operation-id $OP --query 'Operation.Status'

export NS_ID=$(aws servicediscovery list-namespaces \
  --query "Namespaces[?Name=='supportmesh.local'].Id" --output text)

for name in redis billing order knowledge front-desk; do
  ARN=$(aws servicediscovery create-service --name $name --namespace-id $NS_ID \
    --dns-config "RoutingPolicy=MULTIVALUE,DnsRecords=[{Type=A,TTL=10}]" \
    --health-check-custom-config FailureThreshold=1 \
    --query 'Service.Arn' --output text)
  export SD_$(echo $name | tr - _)=$ARN
  echo "$name -> $ARN"
done
```

(The UI needs no Cloud Map name — nothing calls it by DNS; you'll reach it by
public IP.)

---

## Phase 7 — Task definitions, log groups, cluster, services

### 7.1 Render the task defs (fill in account/region/secret ARN)

```bash
mkdir -p /tmp/supportmesh-taskdefs
for f in deploy/ecs/taskdef-*.json; do
  sed -e "s/<ACCOUNT>/$ACCOUNT/g" -e "s/<REGION>/$REGION/g" \
    "$f" > /tmp/supportmesh-taskdefs/$(basename $f)
done
# the secret placeholder now contains real account/region — swap in the exact ARN
sed -i '' "s|arn:aws:secretsmanager:$REGION:$ACCOUNT:secret:supportmesh/auth_secret|$AUTH_SECRET_ARN|" \
  /tmp/supportmesh-taskdefs/taskdef-{billing,order,knowledge,front-desk}.json
```

### 7.2 Log groups + register task defs

```bash
for name in redis billing order knowledge front-desk ui; do
  aws logs create-log-group --log-group-name /supportmesh/$name || true
  aws ecs register-task-definition \
    --cli-input-json file:///tmp/supportmesh-taskdefs/taskdef-$name.json \
    --query 'taskDefinition.taskDefinitionArn' --output text
done
```

### 7.3 Cluster + services — **order matters**

Redis first (everything durable depends on it), then specialists, then Front
Desk (it discovers their cards), then the UI.

```bash
aws ecs create-cluster --cluster-name supportmesh

NETCFG="awsvpcConfiguration={subnets=[$SUBNETS],securityGroups=[$SG_ID],assignPublicIp=ENABLED}"

aws ecs create-service --cluster supportmesh --service-name redis \
  --task-definition supportmesh-redis --desired-count 1 --launch-type FARGATE \
  --network-configuration "$NETCFG" --service-registries "registryArn=$SD_redis"

for name in billing order knowledge; do
  REG_VAR=SD_$name
  aws ecs create-service --cluster supportmesh --service-name $name \
    --task-definition supportmesh-$name --desired-count 1 --launch-type FARGATE \
    --network-configuration "$NETCFG" --service-registries "registryArn=${!REG_VAR}"
done

aws ecs create-service --cluster supportmesh --service-name front-desk \
  --task-definition supportmesh-front-desk --desired-count 1 --launch-type FARGATE \
  --network-configuration "$NETCFG" --service-registries "registryArn=$SD_front_desk"

aws ecs create-service --cluster supportmesh --service-name ui \
  --task-definition supportmesh-ui --desired-count 1 --launch-type FARGATE \
  --network-configuration "$NETCFG"
```

Watch until every service shows `runningCount: 1`:

```bash
watch -n 10 "aws ecs describe-services --cluster supportmesh \
  --services redis billing order knowledge front-desk ui \
  --query 'services[].[serviceName,runningCount,deployments[0].rolloutState]' --output table"
```

---

## Phase 8 — Verify the mesh (the demo script)

Helper to get a service's public IP:

```bash
public_ip () {
  TASK=$(aws ecs list-tasks --cluster supportmesh --service-name $1 \
    --query 'taskArns[0]' --output text)
  ENI=$(aws ecs describe-tasks --cluster supportmesh --tasks $TASK \
    --query "tasks[0].attachments[0].details[?name=='networkInterfaceId'].value" --output text)
  aws ec2 describe-network-interfaces --network-interface-ids $ENI \
    --query 'NetworkInterfaces[0].Association.PublicIp' --output text
}
```

1. **Discovery is real:**
   `curl http://$(public_ip front-desk):8001/.well-known/agent-card.json | jq .`
   — the card should include the `department_jwt` security scheme (auth is on).
2. **The flagship, in the cloud:** open `http://$(public_ip ui):8501`, send
   *"I was charged twice for order #4521 and it still hasn't shipped."*
   Watch the live task board stream `delegated → submitted → working →
   input_required`, answer **4242**, get the merged refund + ETA reply with
   `cost_usd` attached.
3. **Durability (the money demo):** between turn 1 and turn 2, kill Billing —
   `aws ecs update-service --cluster supportmesh --service billing --force-new-deployment`
   — wait for the replacement task, then answer 4242. The resume still works:
   the pause lives in Redis (task store + Front Desk memory + Billing checkpoints).
4. **Graceful degradation:**
   `aws ecs update-service --cluster supportmesh --service order --desired-count 0`,
   send the flagship again in a NEW conversation — the reply arrives without
   Order, with an honest note, no hang. Restore with `--desired-count 1`.
5. **Logs / spend:** structured JSON logs per agent in CloudWatch
   (`/supportmesh/*`); each resolved turn shows its `cost_usd` in the UI.

---

## Phase 9 — TEARDOWN (always, same day)

```bash
# 1. services → 0, then delete
for name in ui front-desk billing order knowledge redis; do
  aws ecs update-service --cluster supportmesh --service $name --desired-count 0
  aws ecs delete-service  --cluster supportmesh --service $name --force
done
aws ecs delete-cluster --cluster supportmesh

# 2. Cloud Map services + namespace
for name in redis billing order knowledge front-desk; do
  SID=$(aws servicediscovery list-services \
    --query "Services[?Name=='$name'].Id" --output text)
  [ -n "$SID" ] && aws servicediscovery delete-service --id $SID
done
aws servicediscovery delete-namespace --id $NS_ID

# 3. logs, secret, ECR, SG  (roles are free — keeping them is fine)
for name in redis billing order knowledge front-desk ui; do
  aws logs delete-log-group --log-group-name /supportmesh/$name || true
done
aws secretsmanager delete-secret --secret-id supportmesh/auth_secret \
  --force-delete-without-recovery
for svc in front_desk billing order knowledge ui; do
  aws ecr delete-repository --repository-name supportmesh-$svc --force
done
aws ec2 delete-security-group --group-id $SG_ID
```

**Final check — this is what makes the bill $0:**

```bash
aws ecs list-clusters && aws ecs list-task-definitions --status ACTIVE --max-items 5
```

No `supportmesh` cluster and no running tasks = done. (Task-definition
*revisions* linger as inactive metadata — they cost nothing.)

---

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| Task stops instantly, `exec format error` in logs | ARM image on X86_64 Fargate | rebuild with `--platform linux/amd64` (Phase 3 note) |
| `CannotPullContainerError` | task has no route to ECR | `assignPublicIp=ENABLED` missing in the service's network config |
| `AccessDeniedException` on Bedrock in logs | model access not granted in THIS region, or task-role policy missing | Phase 0.1 + verify `supportmesh-task` has the `bedrock-invoke` policy |
| Knowledge fails only, `AccessDenied` on `titan-embed` | IAM policy missing Titan | re-put the policy — the in-repo one includes the `InvokeTitanEmbeddings` statement |
| `ResourceInitializationError ... secrets` | execution role can't read the secret | Phase 5's `read-auth-secret` inline policy; check the ARN matches exactly |
| Front Desk logs `no endpoint configured` / peers unreachable | Cloud Map name mismatch or service registered without `--service-registries` | names must be exactly `billing`, `order`, `knowledge`, `front-desk`, `redis` in namespace `supportmesh.local` |
| Peer was down at startup, now up, still not routed | (shouldn't happen — discovery re-fetches after `DISCOVERY_TTL_SECONDS`=30) | wait 30 s; check the peer's `/health` from within the VPC |
| UI unreachable from browser | SG only allows YOUR IP; your IP changed | re-run the Phase 4 `authorize-security-group-ingress` for 8501 with the new `$MYIP` |
| 401 from a specialist | secret mismatch (one service didn't pick up the secret) | all four agents must reference the SAME `$AUTH_SECRET_ARN`; force new deployments |
| Everything healthy but replies are `[mock:...]` | `LLM_PROVIDER` not `bedrock` in the task def | check the rendered task def env; redeploy |

---

## Appendix A — Optional: Jaeger tracing in the cloud

The task defs ship without an OTel endpoint (tracing no-ops). To see the
one-trace-across-four-services story in AWS: run
`jaegertracing/all-in-one:1.57` as one more Fargate service with Cloud Map name
`jaeger`, add
`OTEL_EXPORTER_OTLP_ENDPOINT=http://jaeger.supportmesh.local:4318/v1/traces`
to the four agent task defs, re-register + redeploy, and open the Jaeger UI on
its public IP :16686 (add an SG rule for your IP).

## Appendix B — Optional: business data surviving task replacement

By design each agent reseeds its demo SQLite at container start (clean demo,
$0). The **mesh state** (the pause, tasks, costs) already survives in Redis.
If you additionally want *refund writes* to survive a task replacement: create
an EFS filesystem + access point, add an `efsVolumeConfiguration` volume +
`mountPoints` (`/data`) to the billing/order task defs, and set
`DB_PATH=/data/supportmesh.db`. The entrypoint seeds only when tables are
missing, so a persisted DB is left untouched. **RDS/Aurora is deliberately out
of scope** (project rule: no Postgres) — mention it as the production path;
don't build it.

## Appendix C — Redeploying a code change

```bash
svc=billing   # whichever service changed
docker build --platform linux/amd64 -f agents/$svc/Dockerfile \
  -t $ACCOUNT.dkr.ecr.$REGION.amazonaws.com/supportmesh-$svc:latest .
docker push $ACCOUNT.dkr.ecr.$REGION.amazonaws.com/supportmesh-$svc:latest
aws ecs update-service --cluster supportmesh --service $svc --force-new-deployment
```
