#!/usr/bin/env bash
# Manages the dummy model for local development. See README.md.
set -euo pipefail
cd "$(dirname "$0")"

usage() {
  cat <<'TXT'
Usage: ./dummy-llm.sh <command>

  up               Start the model and register it as a platform AI service (safe to repeat)
  down             Stop the model; the AI service stays registered
  restart          Restart the model, for example after editing server.py
  status           Show the container, the AI service and the agents that use it
  test [message]   Send a message through the backend and print the reply
  logs             Follow the model's log
  remove [--yes]   Delete the AI service and stop the model; asks first unless --yes
TXT
}

backend=
find_backend() {
  backend=$(cd ../.. && docker compose ps --status running -q backend)
  if [ -z "$backend" ]; then
    echo "ERROR: the 'backend' service is not running. Start the stack first: cd docker && docker compose up -d" >&2
    exit 1
  fi
}

in_backend() { docker exec -i "$backend" python - "$@" < service.py; }

case "${1:-}" in
  up)
    find_backend
    project=$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project"}}' "$backend")
    export MATTIN_NETWORK="${MATTIN_NETWORK:-${project}_mattin-network}"
    docker compose up -d --wait
    in_backend register
    ;;
  down) docker compose down ;;
  restart)
    if [ -z "$(docker compose ps -aq dummy-llm)" ]; then
      echo "The model is not started: run ./dummy-llm.sh up" >&2
      exit 1
    fi
    docker compose restart -t 2
    ;;
  status)
    state=$(docker compose ps -a --format '{{.Status}}' dummy-llm)
    echo "Container: ${state:-not started}"
    find_backend
    in_backend status
    ;;
  test)
    find_backend
    in_backend "$@"
    ;;
  logs) docker compose logs -f --tail 50 ;;
  remove)
    find_backend
    code=0
    in_backend remove || code=$?
    if [ "$code" -eq 0 ]; then
      if [ "${2:-}" != --yes ]; then
        read -rp "Delete it? Those agents are left without an AI service. [y/N] " reply || reply=
        [[ "$reply" == [yY] ]] || { echo "Nothing removed"; exit 1; }
      fi
      in_backend remove --yes
    elif [ "$code" -ne 3 ]; then
      exit "$code"
    fi
    docker compose down
    ;;
  -h|--help|help) usage ;;
  *) usage >&2; exit 2 ;;
esac
