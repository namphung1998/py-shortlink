FROM python:3.13-slim
COPY --from=ghcr.io/astral-sh/uv:latest /uv /bin/uv
WORKDIR /app
# The build backend needs README.md and src/ at `uv sync` time;
# migrations/ is read at runtime by shortlink.migrate.
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
COPY migrations ./migrations
COPY docker/uvicorn-log.json ./docker/uvicorn-log.json
RUN uv sync --frozen --no-dev
# So `python -m shortlink.*` and `uvicorn` use the project environment.
ENV PATH="/app/.venv/bin:$PATH"
# --log-config gives uvicorn's own startup lines the JSON format before the
# lifespan calls configure_logging (container logs are JSON only).
CMD ["uvicorn", "shortlink.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--log-config", "docker/uvicorn-log.json"]
