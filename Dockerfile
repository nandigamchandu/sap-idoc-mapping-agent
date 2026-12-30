# syntax=docker/dockerfile:1.7
#
# SAP IDoc Mapping Agent: the web API (uvicorn app.main:app).
#
# Built for common enterprise container rules: pinned base images, multi-stage build, no build tools
# or package managers' caches in the final image, a fixed non-root user, no secrets in the image,
# one process, a health check, OCI labels, and a writable data folder that can be a volume while the
# rest of the filesystem stays read-only.
#
#   docker build -t sap-idoc-mapping-agent:0.2.0 \
#     --build-arg VERSION=0.2.0 --build-arg REVISION=$(git rev-parse --short HEAD) \
#     --build-arg CREATED=$(date -u +%Y-%m-%dT%H:%M:%SZ) --build-arg SOURCE=https://<repository> .
#   docker run --rm -p 8000:8000 --read-only --tmpfs /tmp \
#     -v mapping-data:/data --env-file .env sap-idoc-mapping-agent:0.2.0
#
# Secrets (AZURE_OPENAI_API_KEY) come from the runtime (--env-file, orchestrator secrets), never
# from build arguments or files baked into the image.

ARG PYTHON_IMAGE=python:3.11.14-slim-bookworm
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.9.18

# --- uv, pinned --------------------------------------------------------------------------------
FROM ${UV_IMAGE} AS uv

# --- build: dependencies into a virtual environment ----------------------------------------------
FROM ${PYTHON_IMAGE} AS build

COPY --from=uv /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv

WORKDIR /build
COPY pyproject.toml uv.lock ./
# --frozen: exactly the versions in uv.lock; --no-dev: no test or lint tools in the image.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project

# --- runtime -------------------------------------------------------------------------------------
FROM ${PYTHON_IMAGE} AS runtime

ARG VERSION=0.2.0
ARG REVISION=unknown
ARG CREATED=unknown
# Repository URL, given at build time: --build-arg SOURCE=https://<repository>
ARG SOURCE=unknown

LABEL org.opencontainers.image.title="sap-idoc-mapping-agent" \
    org.opencontainers.image.description="Maps webMethods integrations and writes the mapping specification" \
    org.opencontainers.image.version="${VERSION}" \
    org.opencontainers.image.revision="${REVISION}" \
    org.opencontainers.image.created="${CREATED}" \
    org.opencontainers.image.source="${SOURCE}"

# Security updates of the base image only; nothing else is installed.
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

# Fixed, non-root user and group (no shell, no home), so file ownership is predictable on volumes.
RUN groupadd --system --gid 10001 app \
    && useradd --system --uid 10001 --gid app --no-create-home --shell /usr/sbin/nologin app \
    && mkdir -p /data \
    && chown app:app /data

COPY --from=build /opt/venv /opt/venv

WORKDIR /app
# Application code and the read-only Excel template; owned by root, so the app cannot change them.
COPY app/ ./app/
COPY templates/ ./templates/
COPY config/ ./config/

ENV PATH="/opt/venv/bin:${PATH}" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    APP_ENV=prod \
    LOG_FORMAT=json \
    WORK_DIR=/data \
    AGENT_TEMPLATE_PATH=/app/templates/mapping_spec_template.xlsx

# Uploads, results and reviews of the web API. Mount a volume here; one container per volume.
VOLUME ["/data"]

USER 10001:10001

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health/ready', timeout=4)"]

# One process, run directly (exec form) so it gets SIGTERM and shuts down cleanly.
# --workers 1: run state and the guard against double runs live in this process (docs/OPERATIONS.md).
ENTRYPOINT ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--no-server-header"]
