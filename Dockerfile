FROM node:22-alpine AS frontend
WORKDIR /build/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

FROM python:3.13-alpine

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOT_ROOT=/data/hot/files \
    TMPDIR=/data/hot/spool

RUN addgroup -S app \
    && adduser -S -G app app \
    && mkdir -p /app/static /data \
    && chown -R app:app /app /data

WORKDIR /app
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt
COPY --chown=app:app agent/prompts/ /app/agent/prompts/
COPY --chown=app:app app/ /app/app/
COPY --chown=app:app scripts/ /app/scripts/
COPY --chown=app:app static/ /app/static/
COPY --from=frontend --chown=app:app /build/static/dist/index.html /app/static/dist/index.html

USER app
EXPOSE 8016

HEALTHCHECK --interval=10s --timeout=3s --start-period=5s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8016/health', timeout=2)"]

# One worker: upload sessions serialize state changes with an in-process lock.
CMD ["uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8016", "--workers", "1", "--proxy-headers"]
