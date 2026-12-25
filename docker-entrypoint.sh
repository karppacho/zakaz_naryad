#!/bin/sh
set -eu
if [ "${1:-}" = "zakaz" ] && [ "${2:-}" = "bot" ]; then
    alembic upgrade head
fi
exec "$@"
