# Image for running a Honeyguide worker with the reference application.
FROM python:3.13-slim

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

WORKDIR /app
COPY pyproject.toml uv.lock ./
COPY packages ./packages
COPY examples ./examples

RUN uv sync --frozen --no-dev --all-packages --extra postgres 2>/dev/null \
    || uv sync --no-dev --all-packages

ENV PATH="/app/.venv/bin:${PATH}"
CMD ["honeyguide", "--help"]
