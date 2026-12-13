FROM python:3.12-slim AS builder

# Pinned: bump deliberately, together with the uv used locally and in CI.
COPY --from=ghcr.io/astral-sh/uv:0.13.5 /uv /usr/local/bin/uv

WORKDIR /app

ENV UV_PYTHON_PREFERENCE=only-system

COPY pyproject.toml uv.lock ./

# --locked: fail the build if uv.lock has drifted from pyproject.toml.
RUN uv sync --locked --no-dev --no-install-project


FROM python:3.12-slim

# Run unprivileged; matplotlib only needs a writable cache dir.
RUN useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin atlas

WORKDIR /app

COPY --from=builder /app/.venv /app/.venv

ENV PYTHONPATH=/app \
    MPLCONFIGDIR=/tmp/matplotlib \
    ATLAS_HOST=0.0.0.0 \
    ATLAS_PORT=9141

COPY . .

USER atlas

EXPOSE 9141

# Bound to ATLAS_PORT, like the server itself. The slim image has no curl.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["/app/.venv/bin/python", "-c", "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.environ.get('ATLAS_PORT', '9141') + '/health', timeout=4)"]

# Reads ATLAS_HOST / ATLAS_PORT through atlas.config, so compose can change them.
CMD ["/app/.venv/bin/python", "-m", "atlas.server"]
