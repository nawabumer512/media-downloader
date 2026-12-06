#!/usr/bin/env bash
set -e

node /opt/pot-server/server/build/main.js &
exec uvicorn app:app --host 0.0.0.0 --port "${PORT:-3000}"
