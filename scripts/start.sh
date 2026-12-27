#!/bin/sh
set -eu

# Dynamic hosting PORT support (falls back to API_PORT, then 8000)
LISTEN_PORT="${PORT:-${API_PORT:-8000}}"
case "$LISTEN_PORT" in
  ''|*[!0-9]*)
    echo "Invalid PORT value: must be an integer between 1 and 65535." >&2
    exit 1
    ;;
esac
if [ "$LISTEN_PORT" -lt 1 ] || [ "$LISTEN_PORT" -gt 65535 ]; then
  echo "Invalid PORT value: out of range (1-65535)." >&2
  exit 1
fi

cd /app/backend

# Opt-in migration on container boot (recommended for single-replica hosts only;
# prefer a dedicated release command `alembic upgrade head` when supported).
if [ "${RUN_MIGRATIONS_ON_STARTUP:-false}" = "true" ]; then
  echo "Running Alembic migrations (RUN_MIGRATIONS_ON_STARTUP=true)..."
  python -m alembic upgrade head
fi

# Exactly one worker is REQUIRED: MCP session manager, ChatConcurrencyGuard,
# IP rate limiters, and OrderStatusSimulator are in-process per container.
exec uvicorn app.main:app \
  --host 0.0.0.0 \
  --port "$LISTEN_PORT" \
  --workers 1 \
  --proxy-headers \
  --forwarded-allow-ips="${FORWARDED_ALLOW_IPS:-127.0.0.1}"
