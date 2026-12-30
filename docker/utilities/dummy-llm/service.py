"""Manage the dummy model's platform AI service. Runs INSIDE the backend container (see dummy-llm.sh).
Usage: python - register | status | test [message] | remove [--yes]
"register" is safe to repeat: the service is matched by its endpoint, and an existing one is left as it is.
"remove" without --yes only lists what uses the service; exit code 3 means there is nothing to remove."""
import os
import sys

from db.database import SessionLocal
import models  # noqa: F401 - registers every mapper
from models.agent import Agent
from models.ai_service import AIService, ProviderEnum
from models.app import App
from repositories.ai_service_repository import AIServiceRepository
from services.ai_service_service import AIServiceService
from services.middleware_service import MiddlewareService
from tools.aiServiceTools import create_llm_from_service

ENDPOINT = "http://dummy-llm:9000/v1"
CONFIG = {"provider": ProviderEnum.OpenAI.value, "endpoint": ENDPOINT, "api_key": "dummy", "description": "dummy-chat"}


def find(db):
    return db.query(AIService).filter(AIService.app_id.is_(None), AIService.endpoint == ENDPOINT).first()


def agents_using(db, service_id):
    rows = (db.query(App.name, Agent.name).join(App, App.app_id == Agent.app_id)
            .filter(Agent.service_id == service_id).order_by(App.name, Agent.name))
    return [f"{agent} (App {app})" for app, agent in rows]


def middlewares_using(db, service_id):
    return [f"{name} (App {app.name})" for app in db.query(App).order_by(App.name)
            for name in MiddlewareService.names_using_ai_service(db, app.app_id, service_id)]


def require_connection():
    result = AIServiceService.test_connection_with_config(CONFIG)
    if result["status"] != "success":
        sys.exit(f"The backend cannot reach the dummy model: {result['message']}")


def register(db):
    if os.environ.get("AICT_LOGIN", "").upper() != "LOCAL":
        sys.exit("Refusing to register: AICT_LOGIN is not LOCAL (the dummy model is for local development only)")
    require_connection()
    service, state = find(db), "already registered"
    if service is None:
        service, state = AIService(name="Dummy LLM (local dev)", app_id=None, **CONFIG), "registered"
        db.add(service)
        db.commit()
    print(f"AI service '{service.name}' (id {service.service_id}) {state}. Connection test: OK")


def show_usage(db, service):
    print(f"AI service: '{service.name}' (id {service.service_id})")
    print(f"Agents using it: {', '.join(agents_using(db, service.service_id)) or 'none'}")


def status(db):
    service = find(db)
    if service is None:
        print("AI service: not registered")
    else:
        show_usage(db, service)
    require_connection()
    print("Connection from the backend: OK")


def test(db, message):
    service = find(db)
    if service is None:
        sys.exit("The AI service is not registered: run ./dummy-llm.sh up")
    print(create_llm_from_service(service).invoke(message).content)


def remove(db, confirmed):
    service = find(db)
    if service is None:
        print("AI service: not registered")
        sys.exit(3)
    blockers = middlewares_using(db, service.service_id)
    if blockers:  # same rule as for the AI services of an App
        sys.exit(f"Not removed: these middlewares use it, change them first: {', '.join(blockers)}")
    if not confirmed:
        show_usage(db, service)
        return
    name = service.name
    AIServiceRepository.delete(db, service)
    print(f"AI service '{name}' removed")


def main(args):
    with SessionLocal() as db:
        if args[0] == "test":
            test(db, args[1] if len(args) > 1 else "Hello")
        elif args[0] == "remove":
            remove(db, "--yes" in args)
        else:
            {"register": register, "status": status}[args[0]](db)


if __name__ == "__main__":
    main(sys.argv[1:])
