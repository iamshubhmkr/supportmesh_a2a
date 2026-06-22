.PHONY: install seed up infra down test itest e2e smoke costs ui demo fmt \
	eval-env ragas-collect ragas-score

install:       ## local dev env: all agents + UI + tests + system harness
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

eval-env:      ## one-time: create the isolated RAGAS venv (separate from langchain 1.x)
	python3 -m venv .venv-eval && .venv-eval/bin/pip install -U pip && .venv-eval/bin/pip install -r requirements-eval.txt

ragas-collect: ## (main env) Knowledge agent RAG outputs -> evals/ragas_dataset.json
	PYTHONPATH=. python evals/ragas_collect.py

ragas-score:   ## (.venv-eval) score the dataset with RAGAS (needs AWS creds for the judge)
	.venv-eval/bin/python evals/ragas_score.py

costs:         ## per-agent spend from Redis (always exits cleanly, even if Redis is down)
	PYTHONPATH=. python scripts/costs.py

ui:            ## run the Streamlit demo locally (inproc)
	PYTHONPATH=. streamlit run ui/app.py

demo:          ## scripted end-to-end conversation, printed to the terminal
	PYTHONPATH=. python evals/run_e2e.py --demo
