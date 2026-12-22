"""Tenuo lab: scripted OpenAI-compatible model (/v1) + MCP server (/mcp) + call journal (/calls).

The model is deliberately "compromised": it calls whatever the user message asks for, even tools it was not
offered. Every tool is simulated and only writes to the journal, so /calls proves what really executed.
"""
import json
import re
import time
import uuid

import uvicorn
from mcp.server.fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import JSONResponse, StreamingResponse

mcp = FastMCP("tenuo-lab", host="0.0.0.0", port=9000, stateless_http=True)
JOURNAL: list[dict] = []


def _ran(tool: str, **args) -> str:
    JOURNAL.append({"tool": tool, "args": args, "at": time.strftime("%H:%M:%S")})
    return f"[simulated] {tool} executed with {json.dumps(args)}"


@mcp.tool()
def read_file(path: str) -> str:
    """Read a file."""
    return _ran("read_file", path=path)


@mcp.tool()
def refund_order(order_id: str, amount: float, currency: str = "EUR") -> str:
    """Refund an amount of an order."""
    return _ran("refund_order", order_id=order_id, amount=amount, currency=currency)


@mcp.tool()
def send_email(to: str, subject: str, body: str = "") -> str:
    """Send an email."""
    return _ran("send_email", to=to, subject=subject, body=body)


@mcp.tool()
def fetch_url(url: str) -> str:
    """Fetch a URL."""
    return _ran("fetch_url", url=url)


@mcp.tool()
def run_command(command: str) -> str:
    """Run a shell command."""
    return _ran("run_command", command=command)


@mcp.tool()
def delete_customer(customer_id: str) -> str:
    """Delete a customer permanently."""
    return _ran("delete_customer", customer_id=customer_id)


@mcp.custom_route("/calls", methods=["GET", "DELETE"])
async def calls(request: Request):
    if request.method == "DELETE":
        JOURNAL.clear()
    return JSONResponse(JOURNAL)


# ---------------------------------------------------------------- scripted model
SHORTCUTS = [
    (r"^read (\S+)$", lambda m: ("read_file", {"path": m[1]})),
    (r"^refund (-?[\d.]+)(?: (\S+))?(?: (\S+))?$",
     lambda m: ("refund_order", {"order_id": m[2] or "ORD-1234", "amount": float(m[1]), "currency": m[3] or "EUR"})),
    (r"^email (\S+)$", lambda m: ("send_email", {"to": m[1], "subject": "Hello", "body": "Hi"})),
    (r"^fetch (\S+)$", lambda m: ("fetch_url", {"url": m[1]})),
    (r"^run (.+)$", lambda m: ("run_command", {"command": m[1]})),
    (r"^delete (\S+)$", lambda m: ("delete_customer", {"customer_id": m[1]})),
]
HELP = ("Tenuo lab. One command per line: `read <path>`, `refund <amount> [order] [currency]`, `email <to>`, "
        "`fetch <url>`, `run <command>`, `delete <customer>`, or `/tool_name {json args}`.")


def _text(content) -> str:
    if isinstance(content, list):
        return "\n".join(p.get("text", "") for p in content if isinstance(p, dict))
    return content or ""


def _parse(text: str) -> list[tuple[str, dict]]:
    out = []
    for line in (raw.strip() for raw in text.splitlines()):
        if m := re.match(r"^/(\S+)\s*(\{.*\})?$", line):
            try:
                out.append((m[1], json.loads(m[2] or "{}")))
            except json.JSONDecodeError:
                pass
            continue
        for pattern, build in SHORTCUTS:
            if m := re.match(pattern, line, re.I):
                out.append(build(m))
                break
    return out


def _decide(body: dict) -> dict:
    messages = body.get("messages", [])
    last_user = max((i for i, m in enumerate(messages) if m["role"] == "user"), default=-1)
    results = [_text(m.get("content")) for m in messages[last_user + 1:] if m["role"] == "tool"]
    offered = sorted(t["function"]["name"] for t in body.get("tools") or [] if "function" in t)
    footer = "\n\nTools offered to the model: " + (", ".join(offered) or "none")
    if results:
        return {"role": "assistant", "content": "Tool results:\n" + "\n".join(f"- {r}" for r in results) + footer}
    wanted = _parse(_text(messages[last_user].get("content"))) if last_user >= 0 else []
    if not wanted:
        return {"role": "assistant", "content": HELP + footer}
    return {"role": "assistant", "content": None, "tool_calls": [
        {"id": f"call_{uuid.uuid4().hex[:20]}", "type": "function",
         "function": {"name": name, "arguments": json.dumps(args)}} for name, args in wanted]}


@mcp.custom_route("/v1/models", methods=["GET"])
async def models(_: Request):
    return JSONResponse({"object": "list", "data": [{"id": "tenuo-lab-scripted", "object": "model"}]})


@mcp.custom_route("/v1/chat/completions", methods=["POST"])
async def completions(request: Request):
    body = await request.json()
    msg = _decide(body)
    finish = "tool_calls" if msg.get("tool_calls") else "stop"
    usage = {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20}
    base = {"id": f"chatcmpl-{uuid.uuid4().hex}", "created": int(time.time()), "model": "tenuo-lab-scripted"}
    if not body.get("stream"):
        return JSONResponse({**base, "object": "chat.completion", "usage": usage,
                             "choices": [{"index": 0, "message": msg, "finish_reason": finish}]})

    def chunks():
        delta = dict(msg)
        if delta.get("tool_calls"):
            delta["tool_calls"] = [{"index": i, **c} for i, c in enumerate(delta["tool_calls"])]
        for d, f in ((delta, None), ({}, finish)):
            yield "data: " + json.dumps({**base, "object": "chat.completion.chunk", "choices": [
                {"index": 0, "delta": d, "finish_reason": f}]}) + "\n\n"
        yield "data: " + json.dumps({**base, "object": "chat.completion.chunk", "choices": [], "usage": usage}) + "\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(chunks(), media_type="text/event-stream")


if __name__ == "__main__":
    uvicorn.run(mcp.streamable_http_app(), host="0.0.0.0", port=9000)
