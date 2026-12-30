"""Helpers for the checks of the labs: the public API of Mattin, and the journal of its aimock, with what really happened."""
import json

import httpx

BACKEND = "http://localhost:8000"


def aimock_url(lab):
    return f"http://lab-{lab}:4010"


class Lab:
    """What a check needs: the lab's App through the public API, or ``llm``, its platform AI service."""

    def __init__(self, name, app_id=None, agents=None, key=None, llm=None):
        self.aimock = aimock_url(name)
        self.app_id = app_id
        self.agents = agents or {}  # name -> id
        self.llm = llm
        self.api = httpx.Client(base_url=f"{BACKEND}/public/v1/app/{app_id}", headers={"X-API-KEY": key or ""}, timeout=60)
        self.failed = 0

    def expect(self, name, ok, detail=""):
        self.failed += not ok
        print(f"  {'PASS' if ok else 'FAIL'}  {name}" + ("" if ok else f"\n        {str(detail)[:1500]}"))

    def skip(self, name, reason):
        print(f"  SKIP  {name}: {reason}")

    def call(self, agent, message, conversation_id=None, files=None):
        data = {"message": message} | ({"conversation_id": conversation_id} if conversation_id else {})
        r = self.api.post(f"/chat/{self.agents[agent]}/call", data=data, files=files)
        return r.json() if r.is_success else {"status": f"HTTP {r.status_code}", "response": r.text}

    def call_stream(self, agent, message):
        return self.stream(f"/chat/{self.agents[agent]}/call/stream", data={"message": message})

    def stream(self, path, **kwargs):
        with self.api.stream("POST", path, **kwargs) as r:
            if not r.is_success:
                return [{"type": f"HTTP {r.status_code}", "data": r.read().decode()}]
            return [json.loads(line[5:]) for line in r.iter_lines() if line.startswith("data:")]

    def decide(self, pending, suffix="", **decision):
        path = f"/approvals/{pending['approval_id']}/decisions{suffix}"
        body = {"decisions": [{"action_id": a["action_id"], **decision} for a in pending["actions"]]}
        if suffix:
            return self.stream(path, json=body)
        r = self.api.post(path, json=body)
        return r.json() if r.is_success else {"status": f"HTTP {r.status_code}", "response": r.text}

    def journal(self):
        """The last 1000 requests that the lab's aimock received, oldest first."""
        url = f"{self.aimock}/__aimock/journal"
        total = int(httpx.get(url, params={"limit": 1}, timeout=10).raise_for_status().headers["X-Total-Count"])
        params = {"limit": 1000, "offset": max(0, total - 1000)}
        return httpx.get(url, params=params, timeout=10).raise_for_status().json()

    def fail_next_request(self, status):
        """Make aimock answer the next request with an error, whatever it is."""
        httpx.post(f"{self.aimock}/__aimock/error", json={"status": status}, timeout=10).raise_for_status()

    def seen(self):
        return {e["id"] for e in self.journal()}

    def model_requests(self, since):
        """Bodies of the chat requests received after the journal ids in ``since``."""
        return [e["body"] for e in self.journal() if e["id"] not in since and e["path"] == "/v1/chat/completions"]

    def tool_calls(self, since, tool):
        """Arguments of the calls to an MCP tool received after the journal ids in ``since``."""
        calls = [e["body"] for e in self.journal() if e["id"] not in since and e.get("service") == "mcp" and e.get("body")]
        return [c["params"]["arguments"] for c in calls
                if c.get("method") == "tools/call" and c["params"]["name"] == tool]


def streamed_text(events):
    return "".join(e["data"].get("content", "") for e in events if e.get("type") == "token")


def pending_approval(events):
    return next((e["data"] for e in events if "approval_id" in (e.get("data") or {})), None)
