#!/bin/sh
# Run a hook script with whichever Python works here (python3 on Linux/macOS, usually python on Windows).
# Usage: run.sh <guard|info> <script.py>
# guard: without Python the call is blocked (exit 2). info: the hook only reports a non-blocking error (exit 1).
mode=$1
script="$(dirname "$0")/$2"
for py in python3 python; do
  if "$py" -c 'import sys; sys.exit(sys.version_info[0] != 3)' </dev/null >/dev/null 2>&1; then
    exec "$py" "$script"
  fi
done
echo ".claude hooks need Python 3 on PATH (looked for python3 and python); $2 did not run." >&2
[ "$mode" = guard ] && exit 2
exit 1
