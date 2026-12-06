# ============================================
# Task Manager Backend - Multi-stage Dockerfile
# ============================================

# ── Stage 1: Builder ──────────────────────────────────────────────────
FROM python:3.11-slim AS builder

WORKDIR /build

# Install build dependencies
RUN apt-get update && \
    apt-get install -y --no-install-recommends gcc libpq-dev && \
    rm -rf /var/lib/apt/lists/*

# Copy and install Python dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir --prefix=/install -r requirements.txt

# ── Stage 2: Production ──────────────────────────────────────────────
FROM python:3.11-slim AS production

# Metadata
LABEL maintainer="TaskManager Team"
LABEL description="Task Manager Backend API"

# Release tag or sha-<commit>, passed by CI (see .github/workflows/ci.yml)
ARG APP_VERSION=dev
ENV APP_VERSION=${APP_VERSION}

WORKDIR /app

# Install runtime dependencies
RUN apt-get update && \
    apt-get install -y --no-install-recommends libpq5 curl && \
    rm -rf /var/lib/apt/lists/* && \
    # Create a non-root user for security
    addgroup --system appgroup && \
    adduser --system --ingroup appgroup appuser

# Copy Python packages from the builder stage
COPY --from=builder /install /usr/local

# Copy source code
COPY . .

# Change ownership to the non-root user
RUN chown -R appuser:appgroup /app

# Switch to the non-root user
USER appuser

# Health check
HEALTHCHECK --interval=30s --timeout=10s --start-period=5s --retries=3 \
    CMD curl -f http://localhost:8000/ || exit 1

# Expose port
EXPOSE 8000

# Start the application. Uvicorn takes its worker count from WEB_CONCURRENCY:
# two processes for the 2-vCPU production host (load test, report section 4.5:
# about a third more throughput than one). Running several is safe: WebSocket
# events go through Redis pub/sub, outbox rows are claimed with SKIP LOCKED,
# and each process has its own DB pool (DB_POOL_SIZE + DB_MAX_OVERFLOW).
# Set WEB_CONCURRENCY to change it without rebuilding.
ENV WEB_CONCURRENCY=2
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
