# Ladle app image for Fly.io (issue F1). One process: uvicorn serving app.main:app.
# Base image tag and digest fetched from Docker Hub on 9 Dec 2026 (python:3.12.16-slim-trixie).
FROM python:3.12.16-slim-trixie@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Every runtime dependency, pinned with hashes (requirements.lock). --no-deps means nothing
# unlisted is resolved at build time; --require-hashes refuses any file whose hash differs.
COPY requirements.lock ./
RUN pip install --require-hashes --no-deps -r requirements.lock

# Only what the app needs; never .env, databases, backups or capture files. The app is not
# pip-installed: it runs from /app, so app/db.py finds /app/migrations next to it (and refuses
# to start if that directory is missing or empty).
COPY app/ app/
COPY migrations/ migrations/
ENV PYTHONPATH=/app

EXPOSE 8080
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080", "--workers", "1"]
