FROM ghcr.io/astral-sh/uv:0.14.0 AS uv

FROM python:3.12-slim AS base

WORKDIR /app

# Install exactly what uv.lock pins; --locked fails if it is out of date with pyproject.toml
COPY pyproject.toml uv.lock ./
RUN --mount=from=uv,source=/uv,target=/bin/uv \
    uv sync --locked --no-dev --no-install-project --no-cache
ENV PATH="/app/.venv/bin:$PATH"

RUN useradd --system --uid 10001 --create-home app

# Local development only: fills the S3 emulator with sample tables (docker-compose.local.yml)
FROM base AS seed
RUN --mount=from=uv,source=/uv,target=/bin/uv \
    uv sync --locked --no-install-project --no-cache
COPY lakescope ./lakescope
USER app
CMD ["python", "-m", "lakescope.sample_data"]

# The production image. It must stay the last stage, which is the default build target.
FROM base AS production

COPY lakescope ./lakescope

EXPOSE 8000

USER app

CMD ["uvicorn", "lakescope.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
