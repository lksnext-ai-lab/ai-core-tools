"""Manage the agent labs. Runs INSIDE the backend container (see lab.sh).
Usage: python - install <app-export JSON> | register | status | test [message] | check <lab> | remove <lab> [--yes]
"register" adds the echo model as a platform AI service, for the agents of every App.
"check" goes through the public API with a temporary API key and reads aimock's journal to see what really happened.
"remove" without --yes only lists what it would delete; exit code 3 means that no lab is left."""
import asyncio
import json
import os
import sys

import httpx

from db.database import SessionLocal
import models  # noqa: F401 - registers every mapper
from models.ai_service import AIService, ProviderEnum
from models.agent import Agent
from models.app import App
from repositories.ai_service_repository import AIServiceRepository
from repositories.user_repository import UserRepository
from schemas.export_schemas import AppExportFileSchema
from services.agent_cache_service import CheckpointerCacheService
from services.ai_service_service import AIServiceService
from services.api_key_service import APIKeyService
from services.app_service import AppService
from services import conversation_service
from services.full_app_import_service import FullAppImportService
from services.middleware_service import MiddlewareService
from tools.aiServiceTools import create_llm_from_service

AIMOCK = "http://aimock:4010"
BACKEND = "http://localhost:8000"
APPROVAL, ECHO = "lab-approval", "lab-echo"
APP_NAMES = {APPROVAL: "Lab - Aprobación humana", ECHO: "Lab - Eco"}  # as in each app-export.json
ECHO_CONFIG = {"provider": ProviderEnum.OpenAI.value, "endpoint": f"{AIMOCK}/v1", "api_key": "dummy", "description": ECHO}
PROMPT = "Quiero un reembolso"
DONE, NOT_DONE = "Reembolso del pedido 42 hecho.", "No se ha hecho el reembolso."


def find(db, model):
    """The lab's App. Matched by name too: any other App may use the lab's model, and "remove" must not delete it."""
    return (db.query(App).join(AIService, AIService.app_id == App.app_id)
            .filter(AIService.endpoint == f"{AIMOCK}/v1", AIService.description == model,
                    App.name == APP_NAMES[model]).first())


def platform_service(db):
    """The echo model as a platform AI service, available in every App."""
    return (db.query(AIService).filter(AIService.app_id.is_(None), AIService.endpoint == ECHO_CONFIG["endpoint"],
                                       AIService.description == ECHO).first())


def agents_using(db, service_id):
    rows = (db.query(App.name, Agent.name).join(App, App.app_id == Agent.app_id)
            .filter(Agent.service_id == service_id).order_by(App.name, Agent.name))
    return [f"{agent} (App {app})" for app, agent in rows]


def middlewares_using(db, service_id):
    return [f"{name} (App {app.name})" for app in db.query(App).order_by(App.name)
            for name in MiddlewareService.names_using_ai_service(db, app.app_id, service_id)]


def require_local():
    if os.environ.get("AICT_LOGIN", "").upper() != "LOCAL":
        sys.exit("Refusing to install: AICT_LOGIN is not LOCAL (the labs are for local development only)")


def require_connection():
    result = AIServiceService.test_connection_with_config(ECHO_CONFIG)
    if result["status"] != "success":
        sys.exit(f"The backend cannot reach aimock: {result['message']}")


def register(db):
    require_local()
    require_connection()
    service, state = platform_service(db), "already registered"
    if service is None:
        service, state = AIService(name="Lab Echo (local dev)", app_id=None, **ECHO_CONFIG), "registered"
        db.add(service)
        db.commit()
    print(f"Platform AI service '{service.name}' (id {service.service_id}) {state}. Connection test: OK")


def status(db):
    for model in APP_NAMES:
        app = find(db, model)
        print(f"{APP_NAMES[model]}: " + (f"installed (id {app.app_id})" if app else "not installed"))
    service = platform_service(db)
    if service is None:
        print("Platform AI service: not registered")
    else:
        print(f"Platform AI service: '{service.name}' (id {service.service_id})")
        print(f"Agents using it: {', '.join(agents_using(db, service.service_id)) or 'none'}")
    require_connection()
    print("Connection from the backend: OK")


def test(db, message="Hello"):
    service = platform_service(db)
    if service is None:
        sys.exit("The AI service is not registered: run ./lab.sh up")
    print(create_llm_from_service(service).invoke(message).content)


def install(db, export):
    require_local()
    export = AppExportFileSchema.model_validate(json.loads(export))
    app = find(db, export.ai_services[0].model_name)
    if app is not None:
        print(f"Already installed: App '{app.name}' (id {app.app_id})")
        return
    emails = [e.strip() for e in os.environ.get("AICT_OMNIADMINS", "").split(",") if e.strip()]
    owner = next((u for u in map(UserRepository(db).get_by_email, emails) if u), None)
    if owner is None:
        sys.exit("No AICT_OMNIADMINS user exists yet: log in once first")
    result = FullAppImportService(db).import_full_app(
        export, owner.user_id, api_keys={s.name: "dummy" for s in export.ai_services})
    if result.total_errors:
        sys.exit(f"Import failed: {result.total_errors}")
    for warning in result.total_warnings:
        print(f"Import warning: {warning}")
    print(f"Installed: App '{result.app_name}' (id {result.app_id}), {result.components_imported}")


class Lab:
    def __init__(self, app_id, agents, key):
        self.agents = agents  # name -> id
        self.api = httpx.Client(base_url=f"{BACKEND}/public/v1/app/{app_id}", headers={"X-API-KEY": key}, timeout=60)
        self.failed = 0

    def expect(self, name, ok, detail=""):
        self.failed += not ok
        print(f"  {'PASS' if ok else 'FAIL'}  {name}" + ("" if ok else f"\n        {detail}"))

    def call(self, agent, message):
        r = self.api.post(f"/chat/{self.agents[agent]}/call", data={"message": message})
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


def journal():
    return httpx.get(f"{AIMOCK}/__aimock/journal", params={"limit": 1000}, timeout=10).raise_for_status().json()


def refunds(since):
    """Arguments of the refund calls that reached the MCP server after the journal ids in ``since``."""
    calls = [e["body"] for e in journal() if e["id"] not in since and e["path"].startswith("/mcp") and e.get("body")]
    return [c["params"]["arguments"] for c in calls if c.get("method") == "tools/call"]


def seen():
    return {e["id"] for e in journal()}


def streamed_text(events):
    return "".join(e["data"].get("content", "") for e in events if e.get("type") == "token")


def check_approval(lab):
    agent = "Agente de reembolsos"
    for title, decision, answer, executed in (
        ("approve", {"type": "approve"}, DONE, [{"order": "42"}]),
        ("edit", {"type": "edit", "args": {"order": "7"}}, DONE, [{"order": "7"}]),
        ("reject", {"type": "reject"}, NOT_DONE, []),
        ("reject with a message", {"type": "reject", "message": "Fuera de plazo"}, NOT_DONE, []),
    ):
        print(title)
        before = seen()
        paused = lab.call(agent, PROMPT)
        pending = paused.get("pending_approval")
        lab.expect("the turn pauses for approval", paused["status"] == "requires_approval" and pending, paused)
        if not pending:
            continue
        lab.expect("the tool has not run yet", refunds(before) == [], refunds(before))
        final = lab.decide(pending, **decision)
        lab.expect("final answer", final.get("response") == answer, final)
        lab.expect(f"tool calls = {executed}", refunds(before) == executed, refunds(before))

    print("streaming")
    before = seen()
    events = lab.call_stream(agent, PROMPT)
    pending = next((e["data"] for e in events if "approval_id" in (e.get("data") or {})), None)
    lab.expect("the stream pauses for approval", pending, events)
    if pending:
        events = lab.decide(pending, "/stream", type="approve")
        lab.expect("tokens build the final answer", streamed_text(events) == DONE, events)
        lab.expect("the tool ran once", refunds(before) == [{"order": "42"}], refunds(before))

    print("what the model received")
    before = seen()
    lab.call(agent, "Hola")
    bodies = [e["body"] for e in journal() if e["id"] not in before and e["path"] == "/v1/chat/completions"]
    system = str([m for b in bodies for m in b["messages"] if m["role"] in ("system", "developer")])
    tools = {t["function"]["name"] for b in bodies for t in b.get("tools", [])}
    lab.expect("the agent's system prompt", "LAB-SYSTEM-PROMPT" in system, system)
    lab.expect("the refund tool", "refund" in tools, tools)


def check_echo(lab):
    agent = "Agente eco"
    print("echo")
    before = seen()
    result = lab.call(agent, "Hola, ¿qué tal?")
    text = str(result["response"])
    lab.expect("repeats the message", text.startswith("[echo] You said: Hola, ¿qué tal?\n"), result)
    sent = next(e["body"] for e in journal() if e["id"] not in before and e["path"] == "/v1/chat/completions")
    system = sum(len(m["content"]) for m in sent["messages"] if m["role"] in ("system", "developer"))
    lab.expect("reports the system prompt, messages and tools",
               f"System prompt: {system} characters. Messages received: {len(sent['messages'])}. " in text
               and "refund" in text.split("Tools offered:")[-1], result)
    text = streamed_text(lab.call_stream(agent, "Hola en streaming"))
    lab.expect("repeats it in streaming", text.startswith("[echo] You said: Hola en streaming\n"), text)
    text = str(lab.call(agent, "x" * 600)["response"])
    lab.expect("cuts long messages at 500 characters", text.count("x" * 500) == 1 and "x" * 501 not in text, text)

    before = seen()
    result = lab.call(agent, '/refund {"order": "99"}\n/refund {"order": "98"}')
    ran = sorted(call["order"] for call in refunds(before))
    lab.expect("runs every tool in the message", ran == ["98", "99"], ran)
    text = str(result["response"])
    lab.expect("repeats the tool results", "REFUND-OK order 99" in text and "REFUND-OK order 98" in text, result)
    before = seen()
    result = lab.call(agent, '/refund {"order": }')
    lab.expect("invalid JSON runs nothing", "Invalid JSON" in str(result["response"]) and refunds(before) == [], result)

    result = lab.call("Agente eco con parser", "Hola")
    lab.expect("fills an output parser", result["response"] == {"cliente": "echo", "unidades": 1}, result)

    print("any model")
    reply = httpx.post(f"{AIMOCK}/v1/chat/completions", timeout=10, json={
        "model": "unknown-model", "messages": [{"role": "user", "content": "Hola"}]}).json()
    lab.expect("an unknown model gets the echo", "[echo] You said: Hola" in str(reply), reply)
    lab.expect("the usage is not empty", reply.get("usage", {}).get("prompt_tokens", 0) > 0, reply)
    models_list = httpx.get(f"{AIMOCK}/v1/models", timeout=10)
    lab.expect("the model list answers", models_list.is_success and models_list.json().get("data"), models_list.text)
    with SessionLocal() as db:
        service = platform_service(db)
        reply = service and create_llm_from_service(service).invoke("Hola").content
    lab.expect("the platform AI service answers", "[echo] You said: Hola" in str(reply), reply)


LABS = {"echo": (ECHO, check_echo), "approval": (APPROVAL, check_approval)}


def selected(lab):
    if lab != "all" and lab not in LABS:
        sys.exit(f"Unknown lab '{lab}'. Labs: {', '.join(LABS)}, all")
    return list(LABS.values()) if lab == "all" else [LABS[lab]]


def check(db, lab_name):
    failed, keys = 0, APIKeyService()
    for model, run in selected(lab_name):
        app = find(db, model)
        if app is None:
            sys.exit(f"'{APP_NAMES[model]}' is not installed: run ./lab.sh up {lab_name}")
        app_id, owner_id = app.app_id, app.owner_id
        agents = dict(db.query(Agent.name, Agent.agent_id).filter(Agent.app_id == app_id).all())
        print(f"== {model}")
        key = keys.create_api_key(db, app_id, owner_id, "lab check (temporary)")
        try:
            lab = Lab(app_id, agents, key.key_value)
            run(lab)
            failed += lab.failed
        finally:
            keys.delete_api_key(db, app_id, key.key_id)
    sys.exit(f"\n{failed} check(s) failed" if failed else 0)


async def delete_app(db, app_id):
    """Delete an App. The conversations' memory needs the checkpointer pool, which only the running app opens."""
    await CheckpointerCacheService.initialize_pool()
    try:
        deleted = AppService(db).delete_app(app_id)
        await asyncio.gather(*conversation_service._background_cleanups)
        return deleted
    finally:
        await CheckpointerCacheService.close_pool()


def remove(db, lab_name, confirmed=""):
    chosen = [model for model, _ in selected(lab_name)]
    apps = [app for app in (find(db, model) for model in chosen) if app]
    service = platform_service(db) if ECHO in chosen else None
    if service:
        blockers = middlewares_using(db, service.service_id)
        if blockers:  # same rule as for the AI services of an App
            sys.exit(f"Not removed: these middlewares use the platform AI service, change them first: {', '.join(blockers)}")
    if confirmed != "--yes":
        for app in apps:
            print(f"App '{app.name}' (id {app.app_id}), with all its conversations")
        if service:
            print(f"Platform AI service '{service.name}' (id {service.service_id}). "
                  f"Agents using it: {', '.join(agents_using(db, service.service_id)) or 'none'}")
        if not apps and not service:
            print("Nothing to remove")
        return
    for app_id, name in [(app.app_id, app.name) for app in apps]:
        if not asyncio.run(delete_app(db, app_id)):
            sys.exit(f"App '{name}' (id {app_id}) could not be deleted")
        print(f"App '{name}' (id {app_id}) deleted")
    service = platform_service(db) if ECHO in chosen else None
    if service:
        AIServiceRepository.delete(db, service)
        print("Platform AI service removed")
    if platform_service(db) is None and not any(find(db, model) for model in APP_NAMES):
        sys.exit(3)


if __name__ == "__main__":
    with SessionLocal() as session:
        command, *rest = sys.argv[1:]
        {"install": install, "register": register, "status": status, "test": test, "check": check,
         "remove": remove}[command](session, *rest)
