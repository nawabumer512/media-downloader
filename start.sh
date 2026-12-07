#!/usr/bin/env bash
set -e

node /opt/pot-server/server/build/main.js --port 4416 &
sleep 2
exec uvicorn app:app --host 0.0.0.0 --port "${PORT:-3000}"
