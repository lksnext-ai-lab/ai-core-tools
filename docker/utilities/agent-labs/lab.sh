#!/usr/bin/env bash
# Runs the agent labs against the local Mattin stack. See README.md.
set -euo pipefail
cd "$(dirname "$0")"

usage() {
  cat <<'TXT'
Usage: ./lab.sh <command> [lab]

Labs: echo (default), approval, all

  up [lab]              Start aimock and import the lab's App (safe to repeat)
                        "echo" also registers a platform AI service, for the agents of every App
  check [lab]           Run the lab's checks through the public API
  remove [lab] [--yes]  Delete the lab's App, with its conversations; asks first unless --yes
                        "echo" also deletes the platform AI service. The last lab stops aimock
  status                Show aimock, the labs and the agents that use the platform AI service
  test [message]        Send a message to the echo model through the backend and print the reply
  down                  Stop aimock; everything stays registered
  restart               Restart aimock, for example after editing a lab
  logs                  Follow aimock's log
TXT
}

find_backend() {
  backend=$(cd ../.. && docker compose ps --status running -q backend)
  if [ -z "$backend" ]; then
    echo "ERROR: the 'backend' service is not running. Start the stack first: cd docker && docker compose up -d" >&2
    exit 1
  fi
}

in_backend() { docker exec -i "$backend" python - "$@" < lab.py; }

check_lab() {
  case "$1" in
    echo | approval | all) ;;
    *) echo "Unknown lab '$1'. Labs: echo, approval, all" >&2; exit 2 ;;
  esac
}

case "${1:-}" in
  up)
    lab="${2:-echo}"
    check_lab "$lab"
    find_backend
    project=$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project"}}' "$backend")
    export MATTIN_NETWORK="${MATTIN_NETWORK:-${project}_mattin-network}"
    docker compose up -d --wait
    [ "$lab" = approval ] || in_backend register
    [ "$lab" != all ] || lab='*'
    for app in labs/$lab/app-export.json; do in_backend install "$(cat "$app")"; done
    ;;
  check)
    check_lab "${2:-echo}"
    find_backend
    in_backend check "${2:-echo}"
    ;;
  remove)
    lab=echo yes=
    for arg in "${@:2}"; do
      if [ "$arg" = --yes ]; then yes=1; else lab="$arg"; fi
    done
    check_lab "$lab"
    find_backend
    if [ -z "$yes" ]; then
      in_backend remove "$lab"
      read -rp "Delete all this? Agents using the AI service are left without one. [y/N] " reply || reply=
      [[ "$reply" == [yY] ]] || { echo "Nothing removed"; exit 1; }
    fi
    code=0
    in_backend remove "$lab" --yes || code=$?
    if [ "$code" -eq 3 ]; then docker compose down; else exit "$code"; fi
    ;;
  status)
    state=$(docker compose ps -a --format '{{.Status}}' aimock)
    echo "aimock: ${state:-not started}"
    find_backend
    in_backend status
    ;;
  test)
    find_backend
    in_backend "$@"
    ;;
  down) docker compose down ;;
  restart) docker compose restart -t 2 ;;
  logs) docker compose logs -f --tail 50 ;;
  -h | --help | help) usage ;;
  *) usage >&2; exit 2 ;;
esac
