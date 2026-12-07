#!/usr/bin/env bash
# 用免 root 解压的 PostgreSQL 15 重置本地自测库（仅本机自测用；
# Docker Compose 环境由 postgres 容器首次启动时自动执行 db/init/01_schema.sql）。
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PGBIN="${PGBIN:-/tmp/pgroot/usr/lib/postgresql/15/bin}"
PGHOST="${PGHOST:-127.0.0.1}"
PGPORT="${PGPORT:-54399}"
PGUSER="${PGUSER:-hbuser}"
DB="${DB:-heartbeat_demo}"

"$PGBIN/psql" -v ON_ERROR_STOP=1 -h "$PGHOST" -p "$PGPORT" -U "$PGUSER" -d postgres \
  -c "DROP DATABASE IF EXISTS $DB WITH (FORCE);" \
  -c "CREATE DATABASE $DB;"
"$PGBIN/psql" -v ON_ERROR_STOP=1 -h "$PGHOST" -p "$PGPORT" -U "$PGUSER" -d "$DB" \
  -q -f "$ROOT/db/init/01_schema.sql"
echo "local database $DB reset and seeded."
