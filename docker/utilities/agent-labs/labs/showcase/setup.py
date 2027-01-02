"""What the App export cannot carry: the documents of the silo and the connection to the remote A2A agent."""
import asyncio
import json
from pathlib import Path

from models.a2a_connection import A2AConnection
from models.silo import Silo
from schemas.a2a_connection_schemas import A2AConnectionCreate
from services.a2a_client.errors import A2AClientAppError
from services.a2a_client.factory import build_a2a_connection_service
from services.silo_service import SiloService
from utils.a2a_client_config import get_a2a_client_config

CARD_URL = "http://lab-showcase:4010/a2a"


def index_documents(db, app_id):
    silo_id = db.query(Silo.silo_id).filter(Silo.app_id == app_id, Silo.name == "Documentation").scalar()
    if SiloService.count_docs_in_silo(silo_id, db) == 0:
        documents = json.loads(Path(__file__).with_name("documents.json").read_text())
        for document in documents:  # one by one: aimock gives the same vector to every text of a request
            SiloService.index_multiple_content(silo_id, [document], db)
        print(f"Indexed {len(documents)} documents")


def connect_remote_agent(db, app_id, agent_id):
    service = build_a2a_connection_service(db, get_a2a_client_config())
    connection_id = db.query(A2AConnection.id).filter(A2AConnection.app_id == app_id).scalar()
    if connection_id is None:
        data = A2AConnectionCreate(name="Courier", card_url=CARD_URL)
        try:
            connection_id = asyncio.run(service.create(app_id, data)).id
        except A2AClientAppError as exc:
            print(f"Remote A2A agent not connected ({exc.code}). To enable it, add A2A_CLIENT_ALLOWED_PRIVATE_HOSTS="
                  "lab-showcase to docker/.env, recreate the backend and repeat this command. The rest of the lab works without it")
            return
        print("Remote A2A agent connected")
    service.link_to_agent(agent_id, [connection_id])


def run(db, app, agents):
    app_id = app.app_id
    index_documents(db, app_id)
    connect_remote_agent(db, app_id, agents["Shop assistant"])
