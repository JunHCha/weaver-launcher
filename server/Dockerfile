# Reference image for the compose `reference` profile (ADR-054). Weaver runs
# the api, worker and scheduler on the host; this image is not used for real
# operation. Build context: server/.
FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.9.2 /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    PYTHONUNBUFFERED=1

WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project
COPY src ./src
RUN uv sync --locked --no-dev

ENV PATH="/app/.venv/bin:$PATH"
USER nobody
ENTRYPOINT ["python", "-m", "weaver.app"]
