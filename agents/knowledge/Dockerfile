FROM python:3.11-slim
WORKDIR /app
# Knowledge needs no extra deps now — embeddings are a Bedrock Titan API call
# (no torch / sentence-transformers / chromadb), so it's a base-only image.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY shared/ ./shared/
COPY agents/ ./agents/
COPY data/ ./data/
ENV PYTHONUNBUFFERED=1 PYTHONPATH=/app A2A_MODE=http
EXPOSE 8004
CMD ["uvicorn", "agents.knowledge.main:app", "--host", "0.0.0.0", "--port", "8004"]
