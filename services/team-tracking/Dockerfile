FROM ghcr.io/astral-sh/uv:0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f AS uv

FROM python:3.11-slim

COPY --from=uv /uv /usr/local/bin/uv

WORKDIR /app

# Workspace root manifest + lockfile, the shared package(s), and this service.
COPY pyproject.toml uv.lock ./
COPY packages/ ./packages/
COPY services/team-tracking/ ./services/team-tracking/

# Sync only this member (+ workspace deps) into the root .venv.
RUN uv sync --frozen --no-dev --package team-tracking

ENV PATH="/app/.venv/bin:$PATH"
WORKDIR /app/services/team-tracking

EXPOSE 8000

# Migrations run as a separate deploy step, NOT here.
CMD ["uvicorn", "src.api.app:app", "--host", "0.0.0.0", "--port", "8000"]
