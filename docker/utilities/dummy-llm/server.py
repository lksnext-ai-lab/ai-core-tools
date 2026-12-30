"""Dummy OpenAI-compatible chat model for local development. Standard library only; it never calls a real provider.

- Any message: a fixed-format reply with the message, the size of the system prompt and the tools offered.
- A line "/tool_name {json args}": calls that tool, then replies with its result.
- Structured output (response_format, or a forced tool call): sample data generated from the JSON schema.
"""
import json
import re
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MODEL = "dummy-chat"
CHUNK_DELAY_S = 0.02
MAX_ECHO = 500


def text_of(content) -> str:
    if isinstance(content, list):
        return "\n".join(p.get("text") or f"[{p.get('type')}]" for p in content if isinstance(p, dict))
    return content or ""


def sample(schema: dict, root: dict, depth: int = 0):
    """Smallest reasonable value for a JSON schema."""
    if "$ref" in schema:
        target = root
        for key in schema["$ref"].lstrip("#/").split("/"):
            target = target.get(key, {})
        return sample(target, root, depth + 1) if depth < 8 else None
    for key in ("const", "default"):
        if key in schema:
            return schema[key]
    if schema.get("enum"):
        return schema["enum"][0]
    options = schema.get("anyOf") or schema.get("oneOf") or schema.get("allOf")
    if options:
        return sample(next((o for o in options if o.get("type") != "null"), options[0]), root, depth + 1)
    kind = schema.get("type")
    if isinstance(kind, list):
        kind = next((k for k in kind if k != "null"), "null")
    if kind == "object" or "properties" in schema:
        return {k: sample(v, root, depth + 1) for k, v in schema.get("properties", {}).items()} if depth < 8 else {}
    if kind == "array":
        return [sample(schema.get("items") or {}, root, depth + 1)] if depth < 8 else []
    if kind in ("integer", "number"):
        return schema.get("minimum", 1)
    return {"boolean": True, "null": None}.get(kind, "dummy")


def tool_call(name: str, args) -> dict:
    return {"id": f"call_{uuid.uuid4().hex[:20]}", "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)}}


def answer(body: dict) -> dict:
    messages = body.get("messages") or []
    last_user = max((i for i, m in enumerate(messages) if m.get("role") == "user"), default=-1)
    said = text_of(messages[last_user].get("content")) if last_user >= 0 else ""
    results = [text_of(m.get("content")) for m in messages[last_user + 1:] if m.get("role") == "tool"]
    tools = {t["function"]["name"]: t["function"] for t in body.get("tools") or [] if "function" in t}

    if not results:
        calls = []
        for name, args in re.findall(r"^/(\S+)[ \t]*(\{.*\})?[ \t]*$", said, re.M):
            if name in tools:
                try:
                    calls.append(tool_call(name, json.loads(args or "{}")))
                except json.JSONDecodeError as exc:
                    return {"role": "assistant", "content": f"[dummy] Invalid JSON for /{name}: {exc}"}
        if calls:
            return {"role": "assistant", "content": None, "tool_calls": calls}

    choice = body.get("tool_choice")
    forced = None
    if isinstance(choice, dict):
        forced = tools.get(choice.get("function", {}).get("name"))
    elif choice in ("required", "any") and tools:
        forced = list(tools.values())[-1]  # LangChain appends the structured-output tool last
    if forced:
        schema = forced.get("parameters") or {}
        return {"role": "assistant", "content": None, "tool_calls": [tool_call(forced["name"], sample(schema, schema))]}

    fmt = body.get("response_format") or {}
    if fmt.get("type") == "json_schema":
        schema = fmt["json_schema"].get("schema") or {}
        return {"role": "assistant", "content": json.dumps(sample(schema, schema))}
    if fmt.get("type") == "json_object":
        return {"role": "assistant", "content": '{"dummy": true}'}

    if results:
        reply = "[dummy] Tool results:\n" + "\n".join(f"- {r[:MAX_ECHO]}" for r in results)
    else:
        system = sum(len(text_of(m.get("content"))) for m in messages if m.get("role") in ("system", "developer"))
        reply = (f"[dummy] You said: {said[:MAX_ECHO]}\n\n"
                 f"System prompt: {system} characters. Messages received: {len(messages)}. "
                 f"Tools offered: {', '.join(tools) or 'none'}.")
    return {"role": "assistant", "content": reply}


class Handler(BaseHTTPRequestHandler):
    def _json(self, status: int, payload: dict):
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path.rstrip("/") == "/v1/models":
            return self._json(200, {"object": "list", "data": [{"id": MODEL, "object": "model", "owned_by": "dummy"}]})
        self._json(404, {"error": {"message": f"Not found: {self.path}"}})

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if self.path.rstrip("/") != "/v1/chat/completions":
            return self._json(404, {"error": {"message": f"The dummy model only has chat completions, not {self.path}"}})
        try:
            body = json.loads(raw)
        except json.JSONDecodeError:
            return self._json(400, {"error": {"message": "Invalid JSON"}})
        message = answer(body)
        finish = "tool_calls" if message.get("tool_calls") else "stop"
        prompt, completion = len(raw) // 4, len(json.dumps(message)) // 4
        usage = {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion}
        base = {"id": f"chatcmpl-{uuid.uuid4().hex}", "created": int(time.time()), "model": body.get("model") or MODEL}
        if not body.get("stream"):
            return self._json(200, {**base, "object": "chat.completion", "usage": usage, "choices": [
                {"index": 0, "message": message, "finish_reason": finish}]})

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        if message.get("tool_calls"):
            deltas = [{"role": "assistant", "tool_calls": [
                {"index": i, **c} for i, c in enumerate(message["tool_calls"])]}]
        else:
            deltas = [{"role": "assistant", "content": ""}]
            deltas += [{"content": part} for part in re.findall(r"\s*\S+\s*", message["content"])]
        choices = [[{"index": 0, "delta": d, "finish_reason": None}] for d in deltas]
        choices.append([{"index": 0, "delta": {}, "finish_reason": finish}])
        for choice in choices:
            self._event({**base, "object": "chat.completion.chunk", "choices": choice})
            time.sleep(CHUNK_DELAY_S)
        self._event({**base, "object": "chat.completion.chunk", "choices": [], "usage": usage})
        self.wfile.write(b"data: [DONE]\n\n")

    def _event(self, payload: dict):
        self.wfile.write(f"data: {json.dumps(payload)}\n\n".encode())
        self.wfile.flush()


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 9000), Handler).serve_forever()
