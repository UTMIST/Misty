FROM ghcr.io/astral-sh/uv:0.13.16@sha256:492bbd8e3e2c99944a4c1d7b27710e89394d969552b744997797029223094c09 AS uv

FROM python:3.11-slim

COPY --from=uv /uv /usr/local/bin/uv

WORKDIR /app

# Workspace root manifest + lockfile, the shared package(s), and this service.
COPY pyproject.toml uv.lock ./
COPY packages/ ./packages/
COPY services/llm/ ./services/llm/

# Sync only this member (+ workspace deps) into the root .venv.
RUN uv sync --frozen --no-dev --package llm

ENV PATH="/app/.venv/bin:$PATH"
WORKDIR /app/services/llm

# Run unprivileged (Trivy DS-0002).
RUN useradd --create-home --shell /bin/bash appuser && chown -R appuser:appuser /app
USER appuser

EXPOSE 8002

CMD ["uvicorn", "src.api.app:app", "--host", "0.0.0.0", "--port", "8002"]
