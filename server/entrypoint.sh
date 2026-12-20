#!/bin/sh
set -eu

echo "[entrypoint] Running database migrations..."
if ! uv run --no-sync python -m oj migrate; then
    echo "[entrypoint] ERROR: Database migration failed. Refusing to start server." >&2
    exit 1
fi

echo "[entrypoint] Starting server..."
exec "$@"
