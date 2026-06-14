.PHONY: install seed up infra down test itest e2e smoke costs ui demo fmt

install:       ## local dev env: all agents + UI + tests + evals
	pip install -r requirements-dev.txt

seed:
	PYTHONPATH=. python data/seed_db.py

up:            ## full mesh in Docker (4 agents + redis + jaeger + langfuse + ui)
	docker compose up --build

infra:         ## just redis + jaeger + langfuse
	docker compose up redis jaeger langfuse langfuse-db

down:
	docker compose down -v

test:          ## fast offline unit tests (zero Bedrock spend)
	PYTHONPATH=. pytest -m unit -q

itest:         ## in-process multi-agent integration tests
	PYTHONPATH=. pytest -m integration -q

e2e:           ## scenario harness (respects LLM_PROVIDER; mock by default)
	PYTHONPATH=. python evals/run_e2e.py

smoke:         ## one real Bedrock Converse call to prove the paid path (needs AWS creds)
	PYTHONPATH=. python scripts/bedrock_smoke.py

costs:         ## per-agent spend from Redis (requires running redis)
	PYTHONPATH=. python -c "import redis; from shared.config import get_settings; from shared.costs import CostTracker; r=redis.from_url(get_settings().redis_url); t=CostTracker(r); [print(f'{k:12} calls={v.calls} in={v.in_tokens} out={v.out_tokens} usd={v.usd:.4f}') for k,v in t.report().items()]"

ui:            ## run the Streamlit demo locally (inproc)
	PYTHONPATH=. streamlit run ui/app.py

demo:          ## scripted end-to-end conversation, printed to the terminal
	PYTHONPATH=. python evals/run_e2e.py --demo
