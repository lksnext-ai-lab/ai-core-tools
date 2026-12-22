#!/usr/bin/env bash
# Tenuo lab: ./lab.sh up [owner-email] | check | calls | metrics | down | teardown [--yes]     (see README.md)
set -euo pipefail
cd "$(dirname "$0")"
STACK=(docker compose -f ../../docker-compose.yaml --project-directory ../..)

teardown_py() {  # prints the "LAB: " lines; the whole output when it fails
  local out app
  app=$(sed -n 's/^LAB_APP_ID=//p' .env 2>/dev/null || true)
  out=$("${STACK[@]}" exec -T backend python - ${app:+"$app"} "$@" < teardown.py 2>&1) || { echo "$out" >&2; return 1; }
  sed -n 's/^LAB: //p' <<< "$out"
}

case "${1:-}" in
  up)
    docker compose up -d --wait
    # .env (git-ignored) keeps the lab ids and API key; a key is only created when there is none.
    if grep -qs '^LAB_API_KEY=' .env; then args=(); else args=(--new-key); fi
    out=$("${STACK[@]}" exec -T backend python - "${2:-admin@example.com}" "${args[@]}" < seed.py | tail -n 1)
    python3 - "$out" <<'PY'
import json, os, re, sys
d = json.loads(sys.argv[1])
key = d.get("api_key") or re.search(r"^LAB_API_KEY=(.*)$", open(".env").read(), re.M)[1]
with open(os.open(".env", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
    f.write(f"LAB_API_KEY={key}\nLAB_APP_ID={d['app_id']}\n")
    f.writelines(f"LAB_AGENT_{k.upper()}={v}\n" for k, v in d["agents"].items())
print(f"Seeded App 'Tenuo Lab' (id {d['app_id']}), agents: {d['agents']}")
PY
    ;;
  check) python3 check.py ;;
  calls) curl -fsS "http://127.0.0.1:${LAB_PORT:-9099}/calls" | python3 -m json.tool ;;
  metrics)
    app=$(sed -n 's/^LAB_APP_ID=//p' .env)
    "${STACK[@]}" exec -T postgres sh -c "psql -U \$POSTGRES_USER -d \$POSTGRES_DB -c \"select a.name agent, t.tool_name, t.status, t.policy_reason, t.policy_would_deny would_deny, count(*) from agent_tool_call t join agent_execution_event e using (event_id) join \\\"Agent\\\" a on a.agent_id = e.agent_id where e.app_id = ${app:?run up first} group by 1,2,3,4,5 order by 1,2,3\""
    ;;
  down) docker compose down ;;
  teardown)
    teardown_py
    if [[ "${2:-}" != --yes ]]; then
      read -rp "Delete this, the lab container and .env? [y/N] " answer || answer=
      [[ "$answer" == [yY] ]] || { echo "Nothing deleted"; exit 1; }
    fi
    teardown_py --delete   # first: if it fails, .env and the container stay so it can be retried
    docker compose down
    rm -f .env
    ;;
  *) sed -n 2p "$0"; exit 2 ;;
esac
