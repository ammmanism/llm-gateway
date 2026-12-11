# syntax=docker/dockerfile:1
# Single-container sandbox: gateway modules + in-process mock upstreams.
# Build from repo root:  docker build -f deploy/sandbox/Dockerfile .
FROM python:3.12-slim

RUN apt-get update && apt-get upgrade -y \
    && rm -rf /var/lib/apt/lists/*
RUN groupadd --gid 10001 app \
    && useradd --uid 10001 --gid app --no-create-home --shell /usr/sbin/nologin app

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
COPY tools ./tools
COPY deploy ./deploy

RUN pip install --no-cache-dir --upgrade "setuptools>=78.1.1" \
    && pip install --no-cache-dir . \
    && mkdir -p /app/data && chown app:app /app/data

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PORT=8080
USER app
EXPOSE 8080

HEALTHCHECK --interval=15s --timeout=4s --start-period=15s --retries=5 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=3).close()" || exit 1

CMD ["python", "deploy/sandbox/app.py"]
