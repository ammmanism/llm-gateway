# syntax=docker/dockerfile:1
# Multi-stage slim runtime: build deps never reach the final image,
# the process runs as non-root UID 10001 with a healthcheck.

FROM python:3.12-slim AS builder
WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN python -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir --upgrade pip \
    && /opt/venv/bin/pip install --no-cache-dir --upgrade "setuptools>=78.1.1" \
    && /opt/venv/bin/pip install --no-cache-dir .

FROM python:3.12-slim AS runtime
# Patch base OS packages (Trivy gate: glibc/openssl/zstd HIGHs are
# fixed by the latest Debian security updates available at build time).
RUN apt-get update && apt-get upgrade -y \
    && rm -rf /var/lib/apt/lists/*
# The base image bundles setuptools 70.3 in system site-packages
# (CVE-2025-47273); upgrade it in place so no stale copy ships.
RUN pip install --no-cache-dir --upgrade "setuptools>=78.1.1"
RUN groupadd --gid 10001 app \
    && useradd --uid 10001 --gid app --no-create-home --shell /usr/sbin/nologin app

WORKDIR /app
COPY --from=builder /opt/venv /opt/venv
COPY pyproject.toml README.md ./
COPY src ./src
COPY tools ./tools

ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

# The gateway creates its SQLite key store under ./data at boot; the
# directory must exist and be writable by the non-root runtime user.
RUN mkdir -p /app/data && chown app:app /app/data

USER app
EXPOSE 8000 8001 8002

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import os,urllib.request; p=os.environ.get('HEALTH_PORT','8000'); urllib.request.urlopen(f'http://127.0.0.1:{p}/health', timeout=4).close()" || exit 1

CMD ["uvicorn", "llm_gateway.core.server:app", "--host", "0.0.0.0", "--port", "8000"]
