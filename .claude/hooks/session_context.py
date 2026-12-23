"""SessionStart: add the active specs as context (Claude Code already provides branch and git status)."""
import json
import os
import sys


def main() -> int:
    root = os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()
    specs = os.path.join(root, ".claude", "specs")
    names = sorted(e.name for e in os.scandir(specs) if e.is_dir()) if os.path.isdir(specs) else []
    if names:
        context = "Specs under .claude/specs/ (status in index.yaml): " + ", ".join(names)
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": context}}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
