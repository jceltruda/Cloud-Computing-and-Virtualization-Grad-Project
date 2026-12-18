# AutoApply backend images. Build from backend/ with `docker build --target <api|worker|all> .`
FROM python:3.12-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    AUTOAPPLY_DATA_DIR=/tmp/autoapply

WORKDIR /app/backend

# Dependencies first, so code changes don't reinstall them (or Chromium).
COPY agent/requirements.txt agent/requirements.txt
COPY server/requirements.txt server/requirements.txt
RUN pip install -r server/requirements.txt && useradd --create-home --uid 1000 app

COPY agent agent
COPY server server
COPY onboarding onboarding

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen(os.environ['HEALTH_URL'], timeout=4)"
CMD ["python", "-m", "server"]

# The API: no browser, so it stays small. Its data lives in Postgres and S3.
FROM base AS api
ENV AUTOAPPLY_ROLE=api AUTOAPPLY_HOST=0.0.0.0 AUTOAPPLY_PORT=8080 \
    HEALTH_URL=http://127.0.0.1:8080/api/health
USER app
EXPOSE 8080

FROM base AS browser
# libatomic1: Playwright's bundled Node needs it, and the slim image doesn't have it.
RUN apt-get update && apt-get install -y --no-install-recommends libatomic1 \
    && playwright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/*

# A queue worker: the agent and Chromium.
FROM browser AS worker
ENV AUTOAPPLY_ROLE=worker WORKER_PORT=8081 HEALTH_URL=http://127.0.0.1:8081/health
USER app
EXPOSE 8081

# The single-machine image (Fly and the benchmark baseline): everything in one container, data
# on the /data volume. It stays last so a plain `docker build` picks it.
FROM browser AS all
COPY deploy/entrypoint.sh /entrypoint.sh
RUN mkdir -p /data && chmod +x /entrypoint.sh
ENV AUTOAPPLY_ROLE=all AUTOAPPLY_HOST=0.0.0.0 AUTOAPPLY_PORT=8080 AUTOAPPLY_DATA_DIR=/data \
    HEALTH_URL=http://127.0.0.1:8080/api/health
VOLUME /data
EXPOSE 8080
ENTRYPOINT ["/entrypoint.sh"]
CMD ["python", "-m", "server"]
