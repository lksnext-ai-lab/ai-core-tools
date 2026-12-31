"""PostToolUse (Edit|Write): run eslint on an edited frontend TS/TSX file and return its output as context."""
import json
import os
import shutil
import subprocess
import sys


def main() -> int:
    data = json.load(sys.stdin)
    path = (data.get("tool_input") or {}).get("file_path") or ""
    root = os.environ.get("CLAUDE_PROJECT_DIR") or data.get("cwd") or os.getcwd()
    frontend = os.path.realpath(os.path.join(root, "frontend"))
    target = os.path.realpath(os.path.join(root, path))
    if not target.startswith(frontend + os.sep) or not target.endswith((".ts", ".tsx")) or not os.path.isfile(target):
        return 0
    npx = shutil.which("npx")
    if not npx or not os.path.isdir(os.path.join(frontend, "node_modules", ".bin")):
        return 0
    result = subprocess.run(
        [npx, "--no-install", "eslint", target], cwd=frontend, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=50
    )
    output = (result.stdout + result.stderr).strip()
    if result.returncode and output:
        context = f"eslint flagged the file just edited ({os.path.basename(target)}):\n{output}"
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": context}}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
