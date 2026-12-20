FROM ghcr.io/astral-sh/uv:0.13.16@sha256:492bbd8e3e2c99944a4c1d7b27710e89394d969552b744997797029223094c09 AS uv

FROM python:3.11-slim
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
COPY packages/ ./packages/
COPY services/gateway/ ./services/gateway/
RUN uv sync --frozen --no-dev --package gateway
RUN groupadd --system gateway && useradd --system --gid gateway --create-home gateway
ENV PATH="/app/.venv/bin:$PATH"
WORKDIR /app/services/gateway
USER gateway
EXPOSE 8000
CMD ["uvicorn", "src.api.app:app", "--no-proxy-headers", "--host", "0.0.0.0", "--port", "8000"]
