# Multi-stage Dockerfile for PyRoboSimulator backend

# Stage 1: wheels of all dependencies, with MuJoCo and MCAP recording, which
# /api/v1/sessions needs
FROM python:3.12-slim AS builder

WORKDIR /build

RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml README.md ./
RUN pip wheel --no-cache-dir --wheel-dir /wheels ".[physics,record]" \
    && rm /wheels/pyrobosimulator_backend-*.whl

# Stage 2: Runtime
FROM python:3.12-slim

WORKDIR /app

# The code imports its modules both as src.x and as x.
# Cameras are rendered in software; the container has no GPU or display.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app:/app/src \
    MUJOCO_GL=osmesa

RUN useradd -m -u 1000 appuser

RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    libosmesa6 \
    && rm -rf /var/lib/apt/lists/*

COPY --from=builder /wheels /wheels
RUN pip install --no-cache-dir --no-index /wheels/* && rm -rf /wheels

COPY src/ ./src/
COPY alembic/ ./alembic/
COPY alembic.ini .

USER appuser

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=10s --start-period=10s --retries=3 \
    CMD curl -f http://localhost:8000/health || exit 1

# One worker: users, simulations and sessions are kept in the memory of the
# process, so a second one would not know them.
CMD ["uvicorn", "src.main:app", \
     "--host", "0.0.0.0", \
     "--port", "8000", \
     "--workers", "1", \
     "--access-log"]
