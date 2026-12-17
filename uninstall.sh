#!/usr/bin/env bash
# memdb 되돌리기 — settings.json 에서 이 memdb 의 훅만 뺀다(백업 뒤). DB 는 --drop-db 를 줄 때만 지운다.
# 쓰는 법: ./uninstall.sh [--dry-run] [--home DIR] [--settings FILE] [--drop-db [--yes] [--dsn DSN]]
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY=""
for c in "${MEMDB_PYTHON:-}" python3 python3.13 python3.12 python3.11 python3.10 python3.9 python3.8; do
  [ -n "$c" ] || continue
  p="$(command -v "$c" 2>/dev/null || true)"
  if [ -n "$p" ] && "$p" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)' >/dev/null 2>&1; then
    PY="$p"; break
  fi
done
[ -n "$PY" ] || { echo "memdb 되돌리기: python 3.8 이상을 찾지 못함" >&2; exit 2; }
exec "$PY" "$HERE/lib/memdb_install.py" uninstall "$@"
