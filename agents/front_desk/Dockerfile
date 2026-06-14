FROM python:3.11-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY shared/ ./shared/
COPY agents/ ./agents/
COPY data/ ./data/
ENV PYTHONUNBUFFERED=1 PYTHONPATH=/app A2A_MODE=http
EXPOSE 8001
CMD ["uvicorn", "agents.front_desk.main:app", "--host", "0.0.0.0", "--port", "8001"]
