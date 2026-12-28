# The pip package (Rust core and Python code). The backend has its own image,
# see backend/Dockerfile.

FROM rust:1-slim-bookworm AS builder

# RocksDB is compiled from source, and its bindings need libclang
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential cmake libclang-dev pkg-config python3-dev python3-pip \
    && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir --break-system-packages "maturin>=1.0,<2.0"

WORKDIR /build
COPY Cargo.toml Cargo.lock pyproject.toml README.md LICENSE ./
COPY pyrobosimulator-core/ ./pyrobosimulator-core/
COPY python/ ./python/
RUN maturin build --release --out /wheels

FROM python:3.12-slim

WORKDIR /app
RUN useradd -m -u 1001 appuser

COPY --from=builder /wheels /wheels
RUN pip install --no-cache-dir /wheels/*.whl && rm -rf /wheels
COPY examples/01_basic_engine.py ./examples/

USER appuser

HEALTHCHECK --interval=30s --timeout=10s --start-period=5s --retries=3 \
    CMD python -c "from pyrobosimulator import World; World('ok')" || exit 1

CMD ["pyrobosimulator", "dashboard"]
