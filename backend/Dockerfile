FROM ghcr.io/astral-sh/uv:0.14.0 AS uv

FROM python:3.12-slim

WORKDIR /app

# Install exactly what uv.lock pins; --locked fails if it is out of date with pyproject.toml
COPY pyproject.toml uv.lock ./
RUN --mount=from=uv,source=/uv,target=/bin/uv \
    uv sync --locked --no-dev --no-cache
ENV PATH="/app/.venv/bin:$PATH"

COPY . .

EXPOSE 8000

RUN useradd --system --uid 10001 --create-home app
USER app

CMD ["uvicorn", "src.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
