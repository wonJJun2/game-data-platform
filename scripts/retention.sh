#!/usr/bin/env bash
# 인자 없이 실행하면 미리보기만 합니다.
set -Eeuo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
umask 077
exec .venv/bin/python -m game_data_platform.retention "$@"
