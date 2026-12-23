"""PreToolUse guard (Edit|Write): deny editing secret or sensitive files."""
import json
import re
import sys

SECRET_NAMES = re.compile(r"\.pem$|\.key$|^id_rsa|credentials|^secrets?\.(json|ya?ml)$|^settings\.local\.json$", re.I)
ENV_FILE = re.compile(r"^\.env", re.I)
ENV_TEMPLATE = re.compile(r"\.(example|sample|template)$", re.I)


def is_secret(path: str) -> bool:
    name = re.split(r"[\\/]", path)[-1]
    if ENV_FILE.match(name):
        return not ENV_TEMPLATE.search(name)
    return bool(SECRET_NAMES.search(name))


def main() -> int:
    path = (json.load(sys.stdin).get("tool_input") or {}).get("file_path") or ""
    if is_secret(path):
        print(f"Blocked by .claude guard: {path} looks like a secret/sensitive file. Edit it manually.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
