# Production image for the API (Bonus H).
# Build from the repo root (requirements.txt lives there):
#   docker build -f backend/Dockerfile -t rag-api .
#   docker run --env-file .env -p 8000:8000 rag-api
# Secrets come from the platform's environment variables, never from the image.

FROM python:3.12-slim

# No .pyc files, unbuffered logs (each JSON log line appears at once).
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Dependencies first, so code changes reuse this cached layer.
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY backend/ backend/

# Run as an unprivileged user: a compromised process cannot modify the image.
RUN useradd --create-home --uid 10001 app \
    && chmod +x backend/docker-entrypoint.sh
USER app

# Render and most platforms set $PORT; 8000 locally.
ENV PORT=8000
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ[\"PORT\"]}/api/v1/health', timeout=4)"

ENTRYPOINT ["backend/docker-entrypoint.sh"]
