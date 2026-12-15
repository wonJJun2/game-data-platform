#!/usr/bin/env bash
set -Eeuo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
mode="${1:-}"
if (( $# > 1 )) || [[ -n "$mode" && "$mode" != --keep-runtime ]]; then
    echo "Usage: bash scripts/collect-once.sh [--keep-runtime]" >&2
    exit 2
fi
mkdir -p logs
exec 9>logs/collect-once.lock
flock -n 9 || { echo 'A collection is already running.' >&2; exit 1; }
log="$(mktemp "logs/collect-once-$(date -u +%Y%m%dT%H%M%SZ)-XXXXXX.log")"
exec > >(tee -a "$log") 2>&1
echo "Log: $log"
stop_db=0
cleanup() {
    local status=$?
    trap - EXIT
    if (( stop_db )); then
        docker compose stop db || status=1
    fi
    echo "Finished with exit code $status"
    exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# An Airflow scheduler may race collection. A command-only Gateway may stay online.
running="$(docker compose ps --status running --services)"
if grep -Fxq airflow-scheduler <<< "$running"; then
    echo 'Stop this project’s Airflow scheduler before the one-shot run.'
    exit 1
fi
if grep -Fxq discord-bot <<< "$running"; then
    gateway="$(docker compose ps --status running --quiet discord-bot)"
    envs="$(docker inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$gateway")"
    if grep -Eq '^DISCORD_(NOTIFICATION|PATCH|PRICE)_WORKER_ENABLED=1$' <<< "$envs"; then
        echo 'Existing Discord bot has delivery workers enabled. Collection has not started.'
        exit 1
    fi
fi
if [[ "$mode" == --keep-runtime ]]; then
    docker compose up -d --no-recreate --wait --wait-timeout 90 db discord-bot
else
    if ! grep -Fxq db <<< "$running"; then stop_db=1; fi
    docker compose up -d --no-recreate --wait --wait-timeout 90 db
fi
docker compose run --rm --no-deps --build -T discord-bot \
    uv run --no-dev --no-sync python -m game_data_platform.one_shot
