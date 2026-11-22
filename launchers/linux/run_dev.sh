#!/usr/bin/env bash
# Development server: backend auto-reload + browser.
set -u

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT" || exit 1

export PYTHONPATH="$ROOT/src"
export CPE_DEV=1
export PORT="${PORT:-8080}"

(
    sleep 2
    (xdg-open "http://127.0.0.1:$PORT" >/dev/null 2>&1 || true) &
) &

exec python3 -m uvicorn app.main:app \
    --reload \
    --reload-dir src \
    --host 127.0.0.1 \
    --port "$PORT"
