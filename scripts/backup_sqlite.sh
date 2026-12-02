#!/usr/bin/env sh
set -eu

DATA_DIR="${DATA_DIR:-./data}"
BACKUP_DIR="${BACKUP_DIR:-${DATA_DIR}/backups}"
RETENTION_DAYS="${RETENTION_DAYS:-14}"
DB_PATH="${DATA_DIR}/madou_crawler.db"
STAMP="$(date +%Y%m%d-%H%M%S)"
TARGET="${BACKUP_DIR}/madou_crawler-${STAMP}.db"

mkdir -p "$BACKUP_DIR"
if [ ! -f "$DB_PATH" ]; then
  echo "数据库不存在: $DB_PATH" >&2
  exit 1
fi

# SQLite online backup works while CNMuse is running and captures WAL state.
if command -v sqlite3 >/dev/null 2>&1; then
  sqlite3 "$DB_PATH" ".backup '$TARGET'"
else
  # The host may not have sqlite3; Python's sqlite3 backup API is in the image.
  python - "$DB_PATH" "$TARGET" <<'PY'
import sqlite3, sys
src = sqlite3.connect(sys.argv[1])
dst = sqlite3.connect(sys.argv[2])
with dst:
    src.backup(dst)
dst.close(); src.close()
PY
fi

find "$BACKUP_DIR" -type f -name 'madou_crawler-*.db' -mtime "+$RETENTION_DAYS" -delete
printf '已创建备份: %s\n' "$TARGET"
