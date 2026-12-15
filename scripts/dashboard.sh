#!/usr/bin/env bash
# 항상 127.0.0.1에만 연결합니다. 원격 접속은 docs/ONE-SHOT.md를 참고하세요.
set -Eeuo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
case "${1:-}" in
    set-password) exec .venv/bin/python -m game_data_platform.operations_auth ;;
    '') exec .venv/bin/python -m uvicorn game_data_platform.operations:app --host 127.0.0.1 --port 8089 ;;
    *) echo '사용법: bash scripts/dashboard.sh [set-password]' >&2; exit 2 ;;
esac
