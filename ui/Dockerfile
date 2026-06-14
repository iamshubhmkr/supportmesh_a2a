FROM python:3.11-slim
WORKDIR /app
COPY requirements-ui.txt ./
RUN pip install --no-cache-dir -r requirements-ui.txt
COPY shared/ ./shared/
COPY agents/ ./agents/
COPY ui/ ./ui/
ENV PYTHONUNBUFFERED=1 PYTHONPATH=/app
EXPOSE 8501
CMD ["streamlit", "run", "ui/app.py", "--server.address=0.0.0.0", "--server.port=8501"]
