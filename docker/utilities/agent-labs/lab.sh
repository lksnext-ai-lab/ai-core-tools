#!/usr/bin/env bash
# Runs the agent labs against the local Mattin stack. See README.md.
set -euo pipefail
cd "$(dirname "$0")"

usage() {
  cat <<'TXT'
Usage: ./lab.sh <command> [lab]

Labs: echo (default), approval, showcase, all. Each one has its own aimock

  up [lab]              Start the lab's aimock and install the lab (safe to repeat): its App or, for "echo",
                        a platform AI service for the agents of every App
  check [lab]           Run the lab's checks
  remove [lab] [--yes]  Uninstall the lab, with the conversations of its App, and stop its aimock; asks first unless --yes
  status                Show the labs and the agents that use the echo model
  test [message]        Send a message to the echo model through the backend and print the reply
  down [lab]            Stop the lab's aimock; the lab stays installed
  restart [lab]         Restart the lab's aimock, for example after editing its files
  logs [lab]            Follow the log of the lab's aimock
TXT
}

find_backend() {
  backend=$(cd ../.. && docker compose ps --status running -q backend)
  if [ -z "$backend" ]; then
    echo "ERROR: the 'backend' service is not running. Start the stack first: cd docker && docker compose up -d" >&2
    exit 1
  fi
}

# Copies this folder to a temporary one in the backend container and runs lab.py there.
in_backend() {
  tar -c lab.py labkit.py labs | docker exec -i "$backend" sh -c '
    dir=$(mktemp -d) && trap "rm -rf $dir" EXIT && tar -x -C "$dir" &&
    PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. python "$dir/lab.py" "$@"' lab "$@"
}

# Sets "labs" to the chosen ones.
choose() {
  if [ "$1" = all ]; then
    labs=$(cd labs && echo *)
  elif [ -n "$1" ] && [ -d "labs/$1" ]; then
    labs="$1"
  else
    echo "Unknown lab '$1'. Labs: $(cd labs && echo *) all" >&2
    exit 2
  fi
}

# Runs docker compose for the aimock of one lab.
aimock() { LAB="$1" docker compose -p "mattin-lab-$1" "${@:2}"; }

case "${1:-}" in
  up)
    lab="${2:-echo}"
    choose "$lab"
    find_backend
    project=$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project"}}' "$backend")
    export MATTIN_NETWORK="${MATTIN_NETWORK:-${project}_mattin-network}"
    for name in $labs; do aimock "$name" up -d --wait; done
    in_backend install "$lab"
    ;;
  check)
    choose "${2:-echo}"
    find_backend
    # At the same time: the labs share nothing. Each one prints when it is its turn.
    out=$(mktemp -d) && trap 'rm -rf "$out"' EXIT
    pids=() code=0
    for name in $labs; do in_backend check "$name" >"$out/$name" 2>&1 & pids+=("$!"); done
    for name in $labs; do
      wait "${pids[0]}" || code=1
      pids=("${pids[@]:1}")
      cat "$out/$name"
    done
    exit "$code"
    ;;
  remove)
    lab=echo yes=
    for arg in "${@:2}"; do
      if [ "$arg" = --yes ]; then yes=1; else lab="$arg"; fi
    done
    choose "$lab"
    find_backend
    if [ -z "$yes" ]; then
      in_backend remove "$lab"
      read -rp "Delete all this? Agents using the AI service are left without one. [y/N] " reply || reply=
      [[ "$reply" == [yY] ]] || { echo "Nothing removed"; exit 1; }
    fi
    in_backend remove "$lab" --yes
    for name in $labs; do aimock "$name" down; done
    ;;
  status)
    find_backend
    in_backend status
    ;;
  test)
    find_backend
    in_backend "$@"
    ;;
  down | restart)
    choose "${2:-echo}"
    for name in $labs; do
      if [ "$1" = down ]; then aimock "$name" down; else aimock "$name" restart -t 2; fi
    done
    ;;
  logs)
    choose "${2:-echo}"
    [ "$labs" = "${2:-echo}" ] || { echo "Choose one lab: $labs" >&2; exit 2; }
    aimock "$labs" logs -f --tail 50
    ;;
  -h | --help | help) usage ;;
  *) usage >&2; exit 2 ;;
esac
