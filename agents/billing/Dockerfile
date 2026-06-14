FROM python:3.11-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY shared/ ./shared/
COPY agents/ ./agents/
COPY data/ ./data/
COPY scripts/ ./scripts/
ENV PYTHONUNBUFFERED=1 PYTHONPATH=/app A2A_MODE=http
EXPOSE 8002
# seed the local SQLite on first start (idempotent), then run the server
ENTRYPOINT ["sh", "scripts/docker-entrypoint.sh"]
CMD ["uvicorn", "agents.billing.main:app", "--host", "0.0.0.0", "--port", "8002"]
