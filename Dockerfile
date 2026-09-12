# PredictiveAutoHeal inference API - free-host friendly container.
# The image is prediction-only: it contains no Windows code and no actuator.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY scripts/ ./scripts/
COPY server/ ./server/
COPY models/ ./models/

# /v1/predict only ever loads the artifact; the process never needs write access.
RUN useradd --create-home --uid 10001 appuser \
    && chown -R appuser:appuser /app
USER appuser

ENV MODEL_PATH=/app/models/demo/ai_model_v3.joblib
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.environ.get('PORT', '8000') + '/health', timeout=4)"

# Shell form so the hosting platform's $PORT (Render, HF Spaces, Fly) is honored.
CMD uvicorn server.api:app --host 0.0.0.0 --port "${PORT:-8000}"
