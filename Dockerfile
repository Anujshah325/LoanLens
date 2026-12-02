#stage 1
FROM python:3.13-slim AS builder

WORKDIR /app


COPY --from=ghcr.io/astral-sh/uv:latest /uv /bin/uv


COPY pyproject.toml uv.lock ./


RUN uv sync --frozen --no-dev --no-cache



# Stage 2: Runtime

FROM python:3.13-slim AS runtime

# PYTHONDONTWRITEBYTECODE: Prevents Python from writing .pyc files to disk.
# PYTHONUNBUFFERED: Ensures stdout/stderr are flushed immediately to docker logs.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:$PATH"

WORKDIR /app


# The runtime image never needs uv or pip — the .venv is self-contained.
COPY --from=builder /app/.venv /app/.venv


# Files excluded by .dockerignore (e.g., .env, uploads/, __pycache__/) are skipped.
COPY . .

# Create the uploads directory. In production this is bind-mounted via compose.
RUN mkdir -p uploads

EXPOSE 8000

# Run uvicorn directly from the virtual environment (no uv needed at runtime).
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
