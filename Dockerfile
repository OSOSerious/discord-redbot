# =============================================================================
# NEXUS-PRIME Dockerfile — multi-stage build
#
# Stage 1 (builder): Install build tools + all Python dependencies into an
#                    isolated virtual environment.
# Stage 2 (runtime): Copy only the venv and application source into a clean
#                    slim image and run as the non-root user nexus:nexus.
#
# Build:
#   docker build -t nexus-prime:latest .
#   docker build --target builder -t nexus-prime:dev .   # dev image with build tools
#
# Run (standalone):
#   docker run --env-file .env --rm nexus-prime:latest
# =============================================================================

# -----------------------------------------------------------------------------
# Stage 1 — builder
# Produces /venv with all production Python packages pre-installed.
# This layer is NOT included in the final image.
# -----------------------------------------------------------------------------
FROM python:3.12-slim AS builder

LABEL stage="builder"

# Build-time system dependencies:
#   build-essential + gcc — C extensions (hiredis, aiohttp speedups, etc.)
#   git                   — Red-DiscordBot version introspection at install time
#   libffi-dev            — cffi / cryptography wheel compilation
#   libssl-dev            — OpenSSL headers for pyOpenSSL / aiohttp TLS
#   curl                  — optional: fetching pinned build assets in CI
RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential \
        gcc \
        git \
        libffi-dev \
        libssl-dev \
        curl \
    && rm -rf /var/lib/apt/lists/*

# Upgrade pip and install wheel so binary distributions are preferred.
RUN pip install --no-cache-dir --upgrade pip wheel

WORKDIR /build

# Copy dependency manifest first; maximises Docker layer-cache reuse on
# source-only changes (the install step won't re-run unless pyproject.toml changes).
COPY pyproject.toml ./

# Create a self-contained virtual environment.
# Stage 2 only needs to COPY /venv — no build tools required at runtime.
RUN python -m venv /venv
ENV PATH="/venv/bin:$PATH"

# Install production dependencies (no dev extras).
# The uvloop extra provides a high-performance event loop on Linux; the
# fallback installs without it (macOS compatibility, ARM CI runners, etc.).
RUN pip install --no-cache-dir ".[uvloop]" \
    || pip install --no-cache-dir "."

# Copy the full source tree and install the package itself (no deps — already resolved).
COPY . .
RUN pip install --no-cache-dir --no-deps -e .

# -----------------------------------------------------------------------------
# Stage 2 — runtime
# Minimal production image: slim Python base + venv + application source.
# No compiler, no build tools, no git — significantly reduced attack surface.
# -----------------------------------------------------------------------------
FROM python:3.12-slim AS runtime

LABEL maintainer="NEXUS-PRIME <nexus@example.com>"
LABEL org.opencontainers.image.title="NEXUS-PRIME"
LABEL org.opencontainers.image.description="Red-DiscordBot v3.5+ multi-agent research system"
LABEL org.opencontainers.image.version="0.1.0"
LABEL org.opencontainers.image.source="https://github.com/your-org/nexus-prime"

# Runtime system dependencies only:
#   libffi8   — runtime DSO required by cffi-linked packages
#   libssl3   — TLS for aiohttp / discord.py WebSocket
#   tini      — minimal PID-1 init: signal forwarding + zombie reaping
RUN apt-get update && apt-get install -y --no-install-recommends \
        libffi8 \
        libssl3 \
        tini \
    && rm -rf /var/lib/apt/lists/*

# ---------------------------------------------------------------------------
# Security: non-root user (nexus:nexus, UID/GID 1001)
# Running as root inside a container is a container-escape risk.
# ---------------------------------------------------------------------------
RUN groupadd --gid 1001 nexus \
    && useradd \
        --uid 1001 \
        --gid nexus \
        --home-dir /app \
        --shell /usr/sbin/nologin \
        --no-create-home \
        nexus

# ---------------------------------------------------------------------------
# Filesystem layout
# /app         — application root and HOME for the nexus user
# /app/data    — Red-DiscordBot config + persistent cog state (mount a volume here)
# /app/logs    — structured log output
# /app/cache   — ephemeral embedding / response cache
# ---------------------------------------------------------------------------
WORKDIR /app

RUN mkdir -p /app/data /app/logs /app/cache \
    && chown -R nexus:nexus /app

# Copy the virtual environment from the builder stage.
COPY --from=builder --chown=nexus:nexus /venv /venv

# Copy application source files.
# Only the files needed at runtime are copied; dev configs stay out of the image.
COPY --from=builder --chown=nexus:nexus /build/launcher.py    ./launcher.py
COPY --from=builder --chown=nexus:nexus /build/cogs           ./cogs
COPY --from=builder --chown=nexus:nexus /build/pyproject.toml ./pyproject.toml

# ---------------------------------------------------------------------------
# Environment defaults
# Runtime secrets are injected via --env-file / docker-compose env_file;
# only non-sensitive defaults belong here.
# ---------------------------------------------------------------------------
ENV PATH="/venv/bin:$PATH" \
    PYTHONUNBUFFERED="1" \
    PYTHONDONTWRITEBYTECODE="1" \
    PYTHONASYNCIODEBUG="0" \
    RED_STORAGE_TYPE="json" \
    HOME="/app"

# ---------------------------------------------------------------------------
# Switch to the non-root runtime user
# ---------------------------------------------------------------------------
USER nexus

# ---------------------------------------------------------------------------
# Ports
# 9090 — Prometheus metrics HTTP endpoint (scraped by Prometheus / Grafana agent)
# ---------------------------------------------------------------------------
EXPOSE 9090

# ---------------------------------------------------------------------------
# Health check
# Verifies the Python interpreter and venv are intact; a more thorough check
# would hit a /health HTTP endpoint exposed by the bot's metrics server.
# ---------------------------------------------------------------------------
HEALTHCHECK --interval=30s --timeout=10s --start-period=40s --retries=3 \
    CMD python -c "import redis, discord; print('ok')" || exit 1

# ---------------------------------------------------------------------------
# Entrypoint
# tini as PID-1 ensures SIGTERM is forwarded to launcher.py and zombie child
# processes are reaped cleanly on shutdown.
# ---------------------------------------------------------------------------
ENTRYPOINT ["/usr/bin/tini", "--"]

CMD ["python", "launcher.py", "nexus-prime"]
