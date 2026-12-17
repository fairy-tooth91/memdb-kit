#!/usr/bin/env bash
# memdb 설치 — 사전 점검 → (복사) → 설정 → DB · 스키마 → settings.json 훅 6개 → CLAUDE.md 규칙 조각 → memdb health
# 쓰는 법: ./install.sh [--dry-run] [--home DIR] [--dsn DSN] [--workspace DIR] [--settings FILE]
#                       [--write-claude-md] [--claude-md FILE] [--python PY] [--no-db]
# 자세한 것: README.md 「설치」, python3 lib/memdb_install.py install --help
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# python3.8+ 와 psycopg2 가 함께 있는 python 을 찾는다(--python 을 주면 그것만)
PY=""
args=("$@")
for ((i = 0; i < ${#args[@]}; i++)); do
  case "${args[$i]}" in
    --python) PY="${args[$((i + 1))]:-}" ;;
    --python=*) PY="${args[$i]#--python=}" ;;
  esac
done
ok_py() { "$1" -c 'import sys, psycopg2; sys.exit(0 if sys.version_info >= (3, 8) else 1)' >/dev/null 2>&1; }
if [ -n "$PY" ]; then
  if ! ok_py "$PY"; then
    echo "memdb 설치: $PY 는 python 3.8 이상 + psycopg2 가 아님" >&2; exit 2
  fi
else
  for c in "${MEMDB_PYTHON:-}" python3 python3.13 python3.12 python3.11 python3.10 python3.9 python3.8; do
    [ -n "$c" ] || continue
    p="$(command -v "$c" 2>/dev/null || true)"
    if [ -n "$p" ] && ok_py "$p"; then PY="$p"; break; fi
  done
  if [ -z "$PY" ]; then
    echo "memdb 설치: python 3.8 이상 + psycopg2 를 찾지 못함 (pip install psycopg2-binary, 또는 --python 경로)" >&2
    exit 2
  fi
  set -- "$@" --python "$PY"
fi
exec "$PY" "$HERE/lib/memdb_install.py" install "$@"
