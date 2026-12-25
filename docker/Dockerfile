# syntax=docker/dockerfile:1.7

# ==============================================================================
# Stage 1: Builder — resolve & compile locked production dependencies via uv
# ==============================================================================
FROM python:3.12-slim AS builder

COPY --from=ghcr.io/astral-sh/uv:0.11.21 /uv /uvx /usr/local/bin/

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

WORKDIR /app

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project --python /usr/local/bin/python3

# ==============================================================================
# Stage 2: Runtime — hardened non-root container with read-only app source
# ==============================================================================
FROM python:3.12-slim AS runtime

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    PORT=8080 \
    APP_ENV=prod \
    INTEGRATION_MODE=live \
    SEARCH_MODE=live \
    ALLOW_INTERACTIVE_OAUTH=false

WORKDIR /app

RUN groupadd --system --gid 10001 appgroup \
    && useradd --system --uid 10001 --gid appgroup --create-home --shell /usr/sbin/nologin appuser

# Copy compiled virtualenv and application source owned by root:root (immutable at runtime)
COPY --from=builder --chown=root:root /app/.venv /app/.venv

COPY --chown=root:root agents/ /app/agents/
COPY --chown=root:root db/ /app/db/
COPY --chown=root:root mcp_servers/ /app/mcp_servers/
COPY --chown=root:root models/ /app/models/
COPY --chown=root:root prompts/ /app/prompts/
COPY --chown=root:root security/ /app/security/
COPY --chown=root:root services/ /app/services/
COPY --chown=root:root tools/ /app/tools/
COPY --chown=root:root ui/ /app/ui/
COPY --chown=root:root utils/ /app/utils/
COPY --chown=root:root data/sdr_styles/ /app/data/sdr_styles/
COPY --chown=root:root data/mock_crm.csv /app/data/mock_crm.csv
COPY --chown=root:root alembic.ini config.py main.py worker.py pyproject.toml /app/
COPY --chown=root:root --chmod=0755 docker/entrypoint.sh /app/docker/entrypoint.sh

# Grant appuser write access ONLY to runtime data/temp directories (never /app source)
RUN mkdir -p /app/data /app/tmp /tmp \
    && chown appuser:appgroup /app/data /app/tmp \
    && chmod 1777 /tmp \
    && chmod 0755 /app/docker/entrypoint.sh

USER appuser

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import os, urllib.request; port = os.getenv('PORT', '8080'); urllib.request.urlopen(f'http://127.0.0.1:{port}/health', timeout=3)" || exit 1

ENTRYPOINT ["/app/docker/entrypoint.sh"]
CMD ["web"]
