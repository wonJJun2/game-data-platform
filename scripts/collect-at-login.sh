#!/usr/bin/env bash
set -Eeuo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
for attempt in {1..30}; do
    if timeout 4 docker info --format '{{.ServerVersion}}' >/dev/null 2>&1; then
        exec bash scripts/collect-once.sh --keep-runtime
    fi
    sleep 4
done
echo 'Docker did not become ready; no collection ran.' >&2
exit 1
