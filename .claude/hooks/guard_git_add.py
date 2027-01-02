"""PreToolUse guard (Bash): deny `git add` of everything, of secrets, or of .claude/specs.

A safety net against accidents, not a sandbox: it reads the command text only.
"""
import json
import re
import sys

from guard_secrets import is_secret

# `git add ...` up to the end of that shell command, allowing global options such as `git -C dir add`.
GIT_ADD = re.compile(r"\bgit(?:\s+-{1,2}\S+(?:\s+(?!add\b)[^\s-]\S*)?)*\s+(?:add|stage)\b([^\n;&|]*)")
STAGE_ALL = {"-A", "--all", ".", "./", "*", ":/"}


def problem(command: str) -> str:
    for match in GIT_ADD.finditer(command):
        for raw in match.group(1).split():
            arg = raw.strip("\"'()")
            if arg in STAGE_ALL:
                return f"'git add {arg}' stages indiscriminately. Stage explicit application paths instead."
            if ".claude/specs" in arg.replace("\\", "/") or is_secret(arg):
                return f"refusing to stage internal/secret path {arg}. These are never committed."
    return ""


def main() -> int:
    reason = problem((json.load(sys.stdin).get("tool_input") or {}).get("command") or "")
    if reason:
        print(f"Blocked by .claude guard: {reason}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
