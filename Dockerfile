# Ladle app image for Fly.io (issue F1). One process: uvicorn serving app.main:app.
# Base image tag and digest fetched from Docker Hub on 9 Dec 2026 (python:3.12.16-slim-trixie).
FROM python:3.12.16-slim-trixie@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Only what the app needs; never .env, databases, backups or capture files.
COPY pyproject.toml ./
COPY app/ app/
COPY migrations/ migrations/

# Editable install keeps app/ next to migrations/, which app/db.py finds by path.
RUN pip install -e .

EXPOSE 8080
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080", "--workers", "1"]
