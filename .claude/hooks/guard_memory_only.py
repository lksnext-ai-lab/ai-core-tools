"""PreToolUse guard (Edit|Write) for auditors: they may write their own memory, never the code they review."""
import json
import os
import sys


def main() -> int:
    data = json.load(sys.stdin)
    path = (data.get("tool_input") or {}).get("file_path") or ""
    root = os.environ.get("CLAUDE_PROJECT_DIR") or data.get("cwd") or os.getcwd()
    memory = os.path.realpath(os.path.join(root, ".claude", "agent-memory"))
    target = os.path.realpath(os.path.join(root, path))
    if target.startswith(memory + os.sep):
        return 0
    print(f"Blocked: auditors are read-only and may only write under .claude/agent-memory/. Report {path} as a finding.", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
