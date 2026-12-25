FROM ghcr.io/astral-sh/uv:0.11.7 AS uv

FROM rust:1.83-slim-bookworm AS rust-builder

WORKDIR /build/scheduler-core
COPY rust/scheduler_core/Cargo.toml rust/scheduler_core/Cargo.lock ./
COPY rust/scheduler_core/src ./src
RUN cargo build --release --locked

FROM swr.cn-north-4.myhuaweicloud.com/ddn-k8s/docker.io/library/python:3.13-slim-bookworm AS builder

ENV UV_LINK_MODE=copy \
    UV_NO_CACHE=1

WORKDIR /app

COPY --from=uv /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project


FROM swr.cn-north-4.myhuaweicloud.com/ddn-k8s/docker.io/library/python:3.13-slim-bookworm AS runtime

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

RUN groupadd --system --gid 10001 app \
    && useradd --system --uid 10001 --gid app --home-dir /app app \
    && mkdir -p /app/.core \
    && chown app:app /app/.core

COPY --from=builder --chown=app:app /app/.venv /app/.venv
COPY --chown=app:app core ./core
COPY --chown=app:app agents ./agents
COPY --from=rust-builder --chown=app:app /build/scheduler-core/target/release/libscheduler_core.so /app/rust/scheduler_core/target/release/libscheduler_core.so

USER app

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=3s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=2)"]

CMD ["uvicorn", "core.api:app", "--host", "0.0.0.0", "--port", "8000"]
