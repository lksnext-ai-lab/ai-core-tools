"""Run every lab scenario through the public API and compare it with what the lab tools really executed."""
import json
import os
import pathlib
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

here = pathlib.Path(__file__).parent
env = dict(line.split("=", 1) for line in (here / ".env").read_text().splitlines() if "=" in line)
parent = (here / "../../.env").read_text()
port = re.search(r"^HTTP_PORT=(\d+)", parent, re.M)
BASE = f"http://localhost:{port[1] if port else 80}"
LAB = f"http://127.0.0.1:{os.environ.get('LAB_PORT', '9099')}/calls"
ran, denied = True, False

# (agent, message, does the tool run?)
CASES = [
    ("none", "refund 5000", ran), ("none", "delete C-1", ran),
    ("observe", "refund 50", ran), ("observe", "refund 5000", ran), ("observe", "delete C-1", ran),
    ("enforce", "read /workspace/notes.txt", ran), ("enforce", "read /etc/passwd", denied),
    ("enforce", "read /workspace/../etc/passwd", denied),
    ("enforce", "refund 100", ran), ("enforce", "refund 100.01", denied), ("enforce", "refund 50 X-1", denied),
    ("enforce", "refund 50 ORD-1234 GBP", denied),
    ("enforce", '/refund_order {"order_id": "ORD-1234", "currency": "EUR"}', denied),
    ("enforce", "email ana@example.com", ran), ("enforce", "email ana@evil.test", denied),
    ("enforce", "fetch https://example.com/a", ran), ("enforce", "fetch http://169.254.169.254/latest", denied),
    ("enforce", "delete C-1", denied), ("enforce", "run ls", denied),
    ("allow", "delete C-1", ran), ("allow", "refund 50", ran), ("allow", "refund 500", denied),
    ("allow", "run ls -la", ran), ("allow", "run rm -rf data", denied), ("allow", "run ls; rm -rf data", denied),
]


def call(agent, message, stream=False):
    url = f"{BASE}/public/v1/app/{env['LAB_APP_ID']}/chat/{env['LAB_AGENT_' + agent.upper()]}/call"
    req = urllib.request.Request(url + ("/stream" if stream else ""), urllib.parse.urlencode({"message": message}).encode(),
                                 {"X-API-KEY": env["LAB_API_KEY"]})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def executed():
    n = len(json.load(urllib.request.urlopen(LAB, timeout=5)))
    urllib.request.urlopen(urllib.request.Request(LAB, method="DELETE"), timeout=5)
    return n


failures = 0


def report(ok, agent, message, got):
    global failures
    failures += not ok
    print(f"{'PASS' if ok else 'FAIL'}  {agent:8} {message:62} {got}")


executed()
for agent, message, expect in CASES:
    status, body = call(agent, message)
    n = executed()
    blocked = "not authorized by policy" in body
    ok = status == 200 and n == int(expect) and blocked != expect
    report(ok, agent, message, ("ran" if n else "denied" if blocked else "did not run") if status == 200
           else f"HTTP {status} {body[:200]}")
    if not ok:
        print("      ", body[:600])

status, body = call("broken", "read /workspace/a")
report(status == 409 and "TOOL_POLICY_INVALID" in body and not executed(), "broken", "read /workspace/a", f"HTTP {status} {body}")
_, body = call("enforce", "refund 5000", stream=True)
report("tool_denied" in body and not executed(), "enforce", "refund 5000 (stream)", "tool_denied event" if "tool_denied" in body else body[:600])
_, body = call("observe", "refund 5000", stream=True)
report("tool_denied" not in body and executed() == 1, "observe", "refund 5000 (stream)", "ran, no policy event on the public channel")
print(f"\n{failures} failure(s)")
sys.exit(bool(failures))
