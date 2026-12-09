#!/bin/sh
# Container start: bring the database schema up to date, then serve the API.
# `set -e` stops the container if the migration fails, instead of serving a broken schema.
set -e

cd /app/backend
alembic upgrade head

# --proxy-headers: trust X-Forwarded-For from the platform's proxy, so rate limits and
# logs see the real client IP rather than the proxy's.
exec uvicorn app.main:app \
    --host 0.0.0.0 \
    --port "${PORT:-8000}" \
    --proxy-headers \
    --forwarded-allow-ips="*"
