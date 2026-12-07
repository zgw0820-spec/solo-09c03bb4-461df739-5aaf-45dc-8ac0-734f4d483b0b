#!/usr/bin/env bash
# 本机直接运行 FastAPI（绕过 Docker，用于开发/自测）。
# 前提：已用 scripts/reset_local.sh 起好本地 PostgreSQL。
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT/app"
export DATABASE_URL="${DATABASE_URL:-postgresql://hbuser@127.0.0.1:54399/heartbeat_demo}"
export COPY_BATCH_SLEEP="${COPY_BATCH_SLEEP:-0.4}"
export COPY_BATCH_ROWS="${COPY_BATCH_ROWS:-2000}"
PORT="${PORT:-8000}"
exec python3 -m uvicorn main:app --host 127.0.0.1 --port "$PORT"
