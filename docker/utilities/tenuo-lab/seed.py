"""Seed the "Tenuo Lab" App. Runs INSIDE the backend container (see lab.sh). Safe to re-run: objects are matched
by name inside that App and reset to the definitions below; nothing outside the App is touched.
Usage: python - <owner email>. Last stdout line is JSON with the ids (and the API key when it was just created)."""
import json
import os
import sys

from db.database import SessionLocal
import models  # noqa: F401 - registers every mapper
from models.agent import Agent, AgentMCP
from models.ai_service import AIService
from models.api_key import APIKey
from models.app import App
from models.mcp_config import MCPConfig
from models.middleware import AgentMiddleware, Middleware, MiddlewareType
from models.user import User
from schemas.middleware_schemas import CreateUpdateMiddlewareSchema
from services.api_key_service import APIKeyService
from services.app_service import AppService
from services.middleware_service import MiddlewareService

APP = "Tenuo Lab"
if os.environ.get("AICT_LOGIN") != "LOCAL":
    sys.exit("Refusing to seed: AICT_LOGIN is not LOCAL (this lab is for local development only)")

RULES = {
    "read_file": {"args": {"path": {"type": "subpath", "root": "/workspace"}}},
    "refund_order": {"args": {
        "order_id": {"type": "regex", "pattern": r"^ORD-\d{4}$"},
        "amount": {"type": "range", "min": 0, "max": 100},
        "currency": {"type": "one_of", "values": ["EUR", "USD"]},
    }},
    "send_email": {"args": {"to": {"type": "pattern", "pattern": "*@example.com"},
                            "subject": {"type": "any"}, "body": {"type": "any"}}},
    "fetch_url": {"args": {"url": {"type": "url_safe", "allow_domains": ["example.com"]}}},
    # run_command and delete_customer are deliberately not listed
}
POLICIES = {
    "Lab policy - enforce allowlist": {"default": "deny", "mode": "enforce", "tools": RULES},
    "Lab policy - observe allowlist": {"default": "deny", "mode": "observe", "tools": RULES},
    "Lab policy - enforce default allow": {"default": "allow", "mode": "enforce", "tools": {
        "run_command": {"args": {"command": {"type": "shlex", "allow": ["ls", "cat"]}}},
        "refund_order": {"args": {"amount": {"type": "range", "max": 100}}, "allow_unknown_args": True},
    }},
}
BROKEN = "Lab policy - broken (fails closed)"
AGENTS = {
    "none": ("Lab 1 - No policy", None),
    "observe": ("Lab 2 - Observe", "Lab policy - observe allowlist"),
    "enforce": ("Lab 3 - Enforce allowlist", "Lab policy - enforce allowlist"),
    "allow": ("Lab 4 - Enforce default allow", "Lab policy - enforce default allow"),
    "broken": ("Lab 5 - Broken policy", BROKEN),
}


def upsert(db, model, values, **key):
    row = db.query(model).filter_by(**key).one_or_none()
    if row is None:
        row = model(**key)
        db.add(row)
    for k, v in values.items():
        setattr(row, k, v)
    db.flush()
    return row


db = SessionLocal()
owner = db.query(User).filter_by(email=sys.argv[1]).one_or_none()
if owner is None:
    sys.exit(f"User {sys.argv[1]} does not exist")
app = db.query(App).filter_by(name=APP).one_or_none()
if app is None:
    app = AppService(db).create_or_update_app({"name": APP, "owner_id": owner.user_id}, owner.user_id)
elif app.owner_id != owner.user_id:
    sys.exit(f"An App named {APP!r} already exists with another owner; not touching it")
app_id = app.app_id

service = upsert(db, AIService, {"provider": "OpenAI", "endpoint": "http://tenuo-lab:9000/v1", "api_key": "lab",
                                 "description": "tenuo-lab-scripted"}, app_id=app_id, name="Lab scripted model")
mcp = upsert(db, MCPConfig, {"description": "Simulated tools for the Tenuo lab", "config": {
    "tenuo-lab": {"transport": "streamable_http", "url": "http://tenuo-lab:9000/mcp"}}},
    app_id=app_id, name="Lab tools")
db.commit()

policy_ids = {}
for name, config in POLICIES.items():  # through the real service: validated and compiled by Tenuo
    old = db.query(Middleware).filter_by(app_id=app_id, name=name).one_or_none()
    data = CreateUpdateMiddlewareSchema(name=name, middleware_type="tool_authorization", config=config)
    policy_ids[name] = MiddlewareService.create_or_update_middleware(
        db, app_id, old.middleware_id if old else 0, data).middleware_id
# The API rejects an invalid policy, so this one is written straight to the table.
policy_ids[BROKEN] = upsert(db, Middleware, {
    "middleware_type": MiddlewareType.TOOL_AUTHORIZATION,
    "config": {"default": "deny", "mode": "enforce", "tools": {"read_file": {"args": {"path": {"type": "nope"}}}}},
}, app_id=app_id, name=BROKEN).middleware_id

agent_ids = {}
for key, (name, policy) in AGENTS.items():
    agent = upsert(db, Agent, {"service_id": service.service_id, "has_memory": False, "temperature": 0,
                               "description": policy or "Control: no tool permissions",
                               "system_prompt": "Tenuo lab agent"}, app_id=app_id, name=name)
    agent_ids[key] = agent.agent_id
    for model in (AgentMCP, AgentMiddleware):
        db.query(model).filter_by(agent_id=agent.agent_id).delete()
    db.add(AgentMCP(agent_id=agent.agent_id, config_id=mcp.config_id))
    if policy:
        db.add(AgentMiddleware(agent_id=agent.agent_id, middleware_id=policy_ids[policy], order=0))
db.commit()

out = {"app_id": app_id, "agents": agent_ids}
if "--new-key" in sys.argv:
    for old in db.query(APIKey).filter_by(app_id=app_id, name="tenuo-lab").all():
        db.delete(old)
    db.commit()
    out["api_key"] = APIKeyService().create_api_key(db, app_id, owner.user_id, "tenuo-lab").key_value
print(json.dumps(out))
