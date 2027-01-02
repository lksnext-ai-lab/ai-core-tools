"""Manage the agent labs. Runs INSIDE the backend container, next to the rest of this folder (see lab.sh).
Usage: python lab.py install <lab> | status | test [message] | check <lab> | remove <lab> [--yes]   (<lab> may be "all")
A lab is a folder in labs/ with an app-export.json, a platform-service.json (an AI service for every App), or both.
Optional files: setup.py, whose run(db, app, agents) finishes the installation of the App and must be safe to repeat, and
checks.py, whose run(lab) gets a labkit.Lab. "remove" without --yes only lists what it would delete."""
import asyncio
import importlib.util
import json
import os
import sys
from pathlib import Path

import httpx

from db.database import SessionLocal
import models  # noqa: F401 - registers every mapper
from labkit import Lab, aimock_url
from models.ai_service import AIService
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

LABS = Path(__file__).parent / "labs"


def all_labs():
    return sorted({path.parent.name for kind in ("app-export", "platform-service") for path in LABS.glob(f"*/{kind}.json")})


def selected(lab):
    if lab == "all":
        return all_labs()
    if lab not in all_labs():
        sys.exit(f"Unknown lab '{lab}'. Labs: {', '.join(all_labs())}, all")
    return [lab]


def read(lab, name):
    path = LABS / lab / name
    return json.loads(path.read_text()) if path.exists() else None


def export_of(lab):
    data = read(lab, "app-export.json")
    return data and AppExportFileSchema.model_validate(data)


def script(lab, name):
    """A lab's setup.py or checks.py, or None."""
    path = LABS / lab / f"{name}.py"
    if not path.exists():
        return None
    spec = importlib.util.spec_from_file_location(f"{lab}_{name}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def find(db, lab):
    """The lab's App. Matched by name too: any other App may use the lab's model, and "remove" must not delete it."""
    export = export_of(lab)
    if export is None:
        return None
    return (db.query(App).join(AIService, AIService.app_id == App.app_id)
            .filter(App.name == export.app.name, AIService.endpoint == export.ai_services[0].endpoint,
                    AIService.description == export.ai_services[0].model_name).first())


def agents_of(db, app_id):
    return dict(db.query(Agent.name, Agent.agent_id).filter(Agent.app_id == app_id).all())


def platform_config(lab):
    """The AI service that the lab registers for every App, or None."""
    data = read(lab, "platform-service.json")
    return data and {"name": data["name"], "provider": data["provider"], "endpoint": data["endpoint"],
                     "description": data["model_name"], "api_key": "dummy"}


def platform_service(db, lab):
    config = platform_config(lab)
    if config is None:
        return None
    return (db.query(AIService).filter(AIService.app_id.is_(None), AIService.endpoint == config["endpoint"],
                                       AIService.description == config["description"]).first())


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


def reachable(lab):
    try:
        return httpx.get(f"{aimock_url(lab)}/health", timeout=5).is_success
    except httpx.HTTPError:
        return False


def register(db, lab):
    config = platform_config(lab)
    result = AIServiceService.test_connection_with_config(config)
    if result["status"] != "success":
        sys.exit(f"The connection test of '{config['name']}' failed: {result['message']}")
    service, state = platform_service(db, lab), "already registered"
    if service is None:
        service, state = AIService(app_id=None, **config), "registered"
        db.add(service)
        db.commit()
    print(f"Platform AI service '{service.name}' (id {service.service_id}) {state}. Connection test: OK")


def status(db):
    for lab in all_labs():
        app, service = find(db, lab), platform_service(db, lab)
        installed = [f"App '{app.name}' (id {app.app_id})"] if app else []
        if service:
            users = ", ".join(agents_using(db, service.service_id)) or "none"
            installed.append(f"platform AI service '{service.name}' (id {service.service_id}), agents using it: {users}")
        print(f"{lab}: aimock {'running' if reachable(lab) else 'stopped'}; {'; '.join(installed) or 'not installed'}")


def test(db, message="Hello"):
    service = platform_service(db, "echo")
    if service is None:
        sys.exit("The echo model is not registered: run ./lab.sh up")
    print(create_llm_from_service(service).invoke(message).content)


def import_app(db, lab):
    export = export_of(lab)
    app = find(db, lab)
    if app is not None:
        print(f"Already installed: App '{app.name}' (id {app.app_id})")
        return app
    emails = [e.strip() for e in os.environ.get("AICT_OMNIADMINS", "").split(",") if e.strip()]
    owner = next((u for u in map(UserRepository(db).get_by_email, emails) if u), None)
    if owner is None:
        sys.exit("No AICT_OMNIADMINS user exists yet: log in once first")
    keys = {s.name: "dummy" for s in export.ai_services + export.embedding_services}
    result = FullAppImportService(db).import_full_app(export, owner.user_id, api_keys=keys)
    if result.total_errors:
        sys.exit(f"Import failed: {result.total_errors}")
    for warning in result.total_warnings:
        if "CHANGE_ME" not in warning:  # aimock checks no key
            print(f"Import warning: {warning}")
    print(f"Installed: App '{result.app_name}' (id {result.app_id})")
    return find(db, lab)


def install(db, lab_name):
    labs = selected(lab_name)
    require_local()
    for lab in labs:
        if not reachable(lab):
            sys.exit(f"The backend cannot reach {aimock_url(lab)}")
        if platform_config(lab):
            register(db, lab)
        if export_of(lab):
            app = import_app(db, lab)
            setup = script(lab, "setup")
            if setup:
                setup.run(db, app, agents_of(db, app.app_id))


def check(db, lab_name):
    failed, keys = 0, APIKeyService()
    for name in selected(lab_name):
        checks = script(name, "checks")
        if checks is None:
            continue
        app, service = find(db, name), platform_service(db, name)
        if app is None and service is None:
            sys.exit(f"Lab '{name}' is not installed: run ./lab.sh up {name}")
        print(f"== {name}")
        lab = Lab(name, llm=service and create_llm_from_service(service))
        if app is None:
            checks.run(lab)
        else:
            app_id = app.app_id
            key = keys.create_api_key(db, app_id, app.owner_id, "lab check (temporary)")
            try:
                lab = Lab(name, app_id, agents_of(db, app_id), key.key_value, lab.llm)
                checks.run(lab)
            finally:
                keys.delete_api_key(db, app_id, key.key_id)
        failed += lab.failed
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
    chosen = selected(lab_name)
    apps = [(app.app_id, app.name) for app in (find(db, lab) for lab in chosen) if app]
    services = [service for service in (platform_service(db, lab) for lab in chosen) if service]
    for service in services:
        blockers = middlewares_using(db, service.service_id)
        if blockers:  # same rule as for the AI services of an App
            sys.exit(f"Not removed: these middlewares use '{service.name}', change them first: {', '.join(blockers)}")
    if confirmed != "--yes":
        for app_id, name in apps:
            print(f"App '{name}' (id {app_id}), with all its conversations")
        for service in services:
            print(f"Platform AI service '{service.name}' (id {service.service_id}). "
                  f"Agents using it: {', '.join(agents_using(db, service.service_id)) or 'none'}")
        if not apps and not services:
            print("Nothing installed")
        return
    for service in services:
        name = service.name
        AIServiceRepository.delete(db, service)
        print(f"Platform AI service '{name}' removed")
    for app_id, name in apps:
        if not asyncio.run(delete_app(db, app_id)):
            sys.exit(f"App '{name}' (id {app_id}) could not be deleted")
        print(f"App '{name}' (id {app_id}) deleted")


if __name__ == "__main__":
    with SessionLocal() as session:
        command, *rest = sys.argv[1:]
        {"install": install, "status": status, "test": test, "check": check,
         "remove": remove}[command](session, *rest)
