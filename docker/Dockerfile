# =============================================================================
# StreamVault Multi-Stage Dockerfile
# Optimized for security, size, and build performance
# =============================================================================

# Use Alpine Linux for smaller attack surface and fewer vulnerabilities
FROM python:3.14-alpine AS base

# Build arguments for version tracking (passed from docker-build.yml)
ARG VERSION=dev
ARG BRANCH=unknown
ARG BUILD_DATE
ARG COMMIT_SHA=unknown

# Expose build args as environment variables for runtime access
ENV STREAMVAULT_VERSION=${VERSION} \
    STREAMVAULT_BRANCH=${BRANCH} \
    STREAMVAULT_BUILD_DATE=${BUILD_DATE} \
    STREAMVAULT_COMMIT_SHA=${COMMIT_SHA}

# Install system dependencies with security updates in a single layer
# APK floors use versions available on Alpine 3.24 and 3.25. Keep >= so the
# moving repositories can supply newer packages, including security updates.
# Validate Node in the apk layer so pre-check install layers cannot be reused.
RUN apk update && apk upgrade && \
    apk add --no-cache \
    # Core utilities
    'curl>=8.23.0' \
    'bash>=5.3.9' \
    # Media processing
    'ffmpeg>=8.1.4' \
    'fontconfig>=2.17.1' \
    'ttf-dejavu>=2.37' \
    # Build dependencies for Python packages
    'gcc>=15.2.0' \
    'g++>=15.2.0' \
    'python3-dev>=3.14.11' \
    # libpq headers and pg_config; postgresql-dev is an unversioned virtual package.
    'libpq-dev>=18.7' \
    'musl-dev>=1.2.6' \
    'libffi-dev>=3.8.3' \
    'openssl-dev>=3.5.10' \
    'zlib-dev>=1.4' \
    'cmake>=4.2.3' \
    # Node.js for frontend build
    'nodejs>=24.24.0' \
    'npm>=11.12.1' \
    # Additional tools
    'wget>=1.25.0' \
    'git>=2.54.1' \
    && node_version="$(node --version)" \
    && python -c 'import re, sys; \
        version = sys.argv[1]; \
        match = re.fullmatch(r"v(24|26)\.([0-9]+)\.([0-9]+)", version); \
        minimum = {"24": (24, 0), "26": (15, 1)}; \
        (match and tuple(map(int, match.group(2, 3))) >= minimum[match[1]]) \
            or sys.exit(f"Unsupported Node.js {version!r}; need 24.24.0+ (24.x) or 26.15.1+ (26.x)")' "$node_version" \
    && echo "Using Node.js $node_version" \
    && rm -rf /var/cache/apk/*

# Create non-root user and set up directories
RUN addgroup -g 1000 appuser && \
    adduser -u 1000 -G appuser -s /bin/bash -D appuser && \
    mkdir -p /app/data && \
    chown -R appuser:appuser /app

WORKDIR /app

# =============================================================================
# Stage 1: Python Dependencies (cached separately for optimal layer reuse)
# =============================================================================
FROM base AS python-deps

# Copy the canonical lock inputs before application source for cache reuse.
COPY pyproject.toml uv.lock ./

# Resolve the production export from the lock and install it into the build
# interpreter. uv is removed before this stage is copied into the runtime image.
RUN --mount=type=cache,target=/root/.cache/uv \
    python -m pip install --no-cache-dir uv==0.14.0 && \
    uv export --locked --no-dev --no-emit-project --no-hashes \
      --output-file /tmp/requirements.txt && \
    uv pip install --system --no-cache -r /tmp/requirements.txt && \
    rm /tmp/requirements.txt && \
    python -m pip uninstall --yes uv

# =============================================================================
# Stage 2: Frontend Build (only rebuilt when frontend changes)
# =============================================================================
FROM base AS frontend-builder
WORKDIR /app/frontend

# Copy all frontend source (including pre-built dist from CI if available)
COPY app/frontend/ ./

# Build frontend: skip if pre-built dist exists (from CI pipeline),
# otherwise install dependencies and build from source.
ARG BUILD_ENV=production
RUN --mount=type=cache,target=/root/.npm \
    if [ -d "dist" ] && [ "$(ls -A dist 2>/dev/null)" ]; then \
        echo "✅ Using pre-built frontend from CI/CD pipeline"; \
    elif [ "$BUILD_ENV" = "production" ]; then \
        echo "📦 Building frontend in production mode..."; \
        npm ci --no-audit || exit $?; \
        rm -rf dist; \
        if ! npm run build; then \
            echo "⚠️ Build failed, cleaning cache and retrying..."; \
            rm -rf node_modules/.cache; \
            npm run build; \
        fi; \
    else \
        echo "🔧 Skipping frontend build in development mode..."; \
        mkdir -p dist; \
    fi

# =============================================================================
# Stage 3: Final Production Image
# =============================================================================
FROM python-deps AS final

# Set production environment
ENV NODE_ENV=production \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

# Copy built frontend from frontend stage
COPY --from=frontend-builder /app/frontend/dist /app/app/frontend/dist

# Copy application code and canonical migration configuration
COPY app/ ./app/
COPY migrations/ ./migrations/
COPY alembic.ini ./alembic.ini

# Copy and prepare entrypoint script (fix Windows CRLF line endings)
COPY --chown=appuser:appuser entrypoint.sh /app/entrypoint.sh
RUN sed -i 's/\r$//' /app/entrypoint.sh && \
    chmod +x /app/entrypoint.sh

# Create all necessary directories with correct permissions in a single layer
RUN mkdir -p \
    /app/data \
    /recordings \
    /app/logs/streamlink \
    /app/logs/ffmpeg \
    /app/logs/app \
    /app/config/streamlink && \
    chown -R appuser:appuser /app /recordings && \
    chmod 775 /recordings && \
    chmod -R 775 /app/logs && \
    chmod -R 775 /app/config

# Remove build tools not needed at runtime (reduces attack surface)
# Note: Keeping gcc/g++ because some Python packages need them for runtime extensions
# If you don't need them, uncomment:
# RUN apk del gcc g++ python3-dev musl-dev cmake

# Switch to non-root user for security
USER 1000:1000

# Labels for image metadata (OCI standard)
LABEL org.opencontainers.image.title="StreamVault" \
      org.opencontainers.image.description="Self-hosted Twitch stream recorder" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.source="https://github.com/Serph91P/StreamVault" \
      org.opencontainers.image.revision="${COMMIT_SHA}" \
      org.opencontainers.image.ref.name="${BRANCH}" \
      org.opencontainers.image.created="${BUILD_DATE}"

# Health check for container orchestration
# Uses the /api/health/live endpoint for lightweight liveness checks
HEALTHCHECK --interval=30s --timeout=10s --start-period=40s --retries=3 \
    CMD ["python", "-m", "app.healthcheck"]

EXPOSE 7000

ENTRYPOINT ["/app/entrypoint.sh"]

# =============================================================================
# Stage 4: Minimal Runtime (for maximum size reduction)
# This stage removes build tools and creates the smallest possible image
# =============================================================================
FROM python:3.14-alpine AS runtime

# COPY does not inherit build arguments or environment from unrelated stages.
ARG VERSION=dev
ARG BRANCH=unknown
ARG BUILD_DATE=unknown
ARG COMMIT_SHA=unknown
ENV STREAMVAULT_VERSION=${VERSION} \
    STREAMVAULT_BRANCH=${BRANCH} \
    STREAMVAULT_BUILD_DATE=${BUILD_DATE} \
    STREAMVAULT_COMMIT_SHA=${COMMIT_SHA}

# Install only runtime dependencies (no build tools)
# Keep the shared package floors aligned with base and libpq with libpq-dev.
RUN apk upgrade --no-cache && apk add --no-cache \
    'curl>=8.23.0' \
    'bash>=5.3.9' \
    'ffmpeg>=8.1.4' \
    'fontconfig>=2.17.1' \
    'ttf-dejavu>=2.37' \
    'libpq>=18.7' && \
    addgroup -g 1000 appuser && \
    adduser -u 1000 -G appuser -s /bin/bash -D appuser

# Copy the lock-built production packages and executables. uv was removed in the
# build stage; runtime cleanup below removes pip and its bundled build tooling.
COPY --from=python-deps /usr/local/lib/python3.14/site-packages /usr/local/lib/python3.14/site-packages
COPY --from=python-deps /usr/local/bin /usr/local/bin

RUN python -m pip uninstall --yes pip && \
    chmod -R a+rX /bin /lib /usr/bin /usr/lib /usr/sbin /usr/share /usr/local/bin /usr/local/lib/python3.14/site-packages

# Copy application from final stage
COPY --from=final --chown=appuser:appuser /app /app

# Create runtime directories that are not part of /app but required at startup.
# Without this, starting the container without a volume mount for /recordings
# fails with PermissionError because appuser cannot create /recordings at /.
RUN mkdir -p /recordings && \
    chown -R appuser:appuser /recordings && \
    chmod 775 /recordings

USER 1000:1000
WORKDIR /app

# Labels for image metadata (OCI standard)
LABEL org.opencontainers.image.title="StreamVault" \
      org.opencontainers.image.description="Self-hosted Twitch stream recorder" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.source="https://github.com/Serph91P/StreamVault" \
      org.opencontainers.image.revision="${COMMIT_SHA}" \
      org.opencontainers.image.ref.name="${BRANCH}" \
      org.opencontainers.image.created="${BUILD_DATE}"

# Health check for container orchestration
HEALTHCHECK --interval=30s --timeout=10s --start-period=40s --retries=3 \
    CMD ["python", "-m", "app.healthcheck"]

EXPOSE 7000

ENTRYPOINT ["/app/entrypoint.sh"]