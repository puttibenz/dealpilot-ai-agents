#!/usr/bin/env sh
set -eu

MODE="${1:-web}"
if [ "$#" -gt 0 ]; then
    shift
fi

case "$MODE" in
    web)
        exec uvicorn ui.app:app \
            --host 0.0.0.0 \
            --port "${PORT:-8080}" \
            --proxy-headers \
            --forwarded-allow-ips='*' \
            --timeout-graceful-shutdown 30 \
            "$@"
        ;;
    worker)
        exec python -m worker "$@"
        ;;
    batch)
        exec python main.py "$@"
        ;;
    migrate)
        exec alembic upgrade head "$@"
        ;;
    *)
        exec "$MODE" "$@"
        ;;
esac
