# syntax=docker/dockerfile:1.7
# Hardened multi-stage server image for Agentostat (replay and review services).
# Installs ONLY the locked server runtime graph — excludes optional checkout-only lab groups.
# Pin base images by immutable digest in release CI before publishing.

ARG PYTHON_IMAGE=python:3.12-slim-bookworm
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.11.23

FROM ${UV_IMAGE} AS uvbin

FROM ${PYTHON_IMAGE} AS builder
COPY --from=uvbin /uv /usr/local/bin/uv
WORKDIR /build
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_NO_DEV=1

COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src

# Export locked server dependencies (verified hashes) and build the first-party wheel.
RUN uv export --frozen --extra server --no-default-groups --no-emit-project \
      --output-file /tmp/server-requirements.txt && \
    uv build --wheel --out-dir /tmp/dist && \
    uv venv /opt/venv && \
    uv pip install --python /opt/venv/bin/python --require-hashes --no-deps \
      -r /tmp/server-requirements.txt && \
    uv pip install --python /opt/venv/bin/python --no-deps /tmp/dist/agentostat-*.whl

FROM ${PYTHON_IMAGE} AS runtime
ENV PATH="/opt/venv/bin:${PATH}" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN groupadd --gid 10001 agentostat && \
    useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin agentostat

COPY --from=builder --chown=10001:10001 /opt/venv /opt/venv

USER 10001:10001
WORKDIR /
EXPOSE 8080

# Override module to `quality_engine.review_server:app` for the review deployment.
CMD ["python", "-I", "-B", "-m", "uvicorn", "quality_engine.identity:app", "--factory", "--host", "0.0.0.0", "--port", "8080", "--no-proxy-headers", "--no-access-log", "--limit-concurrency", "32", "--timeout-graceful-shutdown", "15"]
