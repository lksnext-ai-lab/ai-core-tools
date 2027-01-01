"""Shared harness of the agent/silo search tool tests: real rows and tool building, fake LLM, graph and store."""

from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from langchain_core.documents import Document
from models.agent import Agent, AgentTool
from models.output_parser import OutputParser
from models.repository import Repository
from models.silo import Silo
from repositories.agent_execution_repository import AgentExecutionRepository
from sqlalchemy.orm import Session
from tools import agentTools

from tests.factories import AIServiceFactory, EmbeddingServiceFactory, configure_factories

VALUES = {"region": ["eu", "us"], "year": ["2023"]}


def make_silo(db, app, name, fields=None, repository=True, vector_db_type="PGVECTOR", **kw):
    """A silo with its own metadata definition (``fields``: {name: type}) and, unless told not, a repository."""
    configure_factories(db)
    parser = None
    if fields is not None:
        parser = OutputParser(
            name=f"meta-{name}", app_id=app.app_id,
            fields=[{"name": n, "type": t, "description": f"the {n}"} for n, t in fields.items()],
        )
        db.add(parser)
        db.flush()
    silo = Silo(
        name=name, app_id=app.app_id, vector_db_type=vector_db_type,
        silo_type="REPO" if repository else "CUSTOM",
        metadata_definition_id=parser.parser_id if parser else None,
        embedding_service_id=EmbeddingServiceFactory(app=app).service_id,
        **kw,
    )
    db.add(silo)
    db.flush()
    if repository:
        db.add(Repository(name=f"{name} repository", app_id=app.app_id, silo_id=silo.silo_id,
                          type="files", status="active"))
        db.flush()
    return silo


def make_agent(db, app, name, *silos, tools=(), **kw):
    configure_factories(db)
    agent = Agent(
        name=name, description=f"{name} description", system_prompt="s", app_id=app.app_id,
        service_id=AIServiceFactory(app=app).service_id, has_memory=False, **kw,
    )
    agent.set_silo_ids([silo.silo_id for silo in silos])
    db.add(agent)
    db.flush()
    for tool in tools:
        db.add(AgentTool(agent_id=agent.agent_id, tool_id=tool.agent_id))
    db.flush()
    return agent


class Store:
    """Stands for ``SiloService.get_silo_retriever``: records every search and returns ``docs`` of its silo."""

    def __init__(self):
        self.calls = []  # (silo_id, search_params)
        self.docs = {}
        self.broken = set()

    def __call__(self, silo_id, search_params=None):
        self.calls.append((silo_id, search_params))
        if silo_id in self.broken:
            raise ConnectionError("store down")
        retriever = MagicMock()
        retriever.ainvoke = AsyncMock(return_value=list(self.docs.get(silo_id, [])))
        return retriever


def document(content, **metadata):
    return Document(page_content=content, metadata=metadata)


@contextmanager
def runtime(db, real_store=None):
    """Patch what is outside the tool building. Own sessions of the runtime read the test transaction.

    With ``real_store`` (a vector store), searches and metadata values are read from it instead of the fakes.
    """

    def session():
        return Session(bind=db.get_bind(), join_transaction_mode="create_savepoint")

    store = Store()
    graphs = []
    values = MagicMock(side_effect=lambda silo_id, field, db=None, **kw: list(VALUES.get(field, [])))

    def graph(**kw):
        graphs.append(kw)
        return MagicMock()

    if real_store is None:
        stores = (
            patch("services.silo_service.SiloService.get_silo_retriever", new=store),
            patch("services.metadata_values_cache_service.MetadataValuesCacheService.get_distinct_values",
                  new=values),
        )
    else:
        stores = (
            patch("services.silo_service.SessionLocal", session),
            patch("services.silo_service._get_vector_store", new=lambda *args, **kwargs: real_store),
        )

    with (
        patch("db.database.SessionLocal", session),
        patch.object(agentTools, "SessionLocal", session),
        patch.object(agentTools, "get_llm", return_value=object()),
        patch.object(agentTools, "create_langchain_agent", side_effect=graph),
        patch.object(agentTools.MCPClientManager, "get_client", new=AsyncMock(return_value=None)),
        patch("tools.middleware.factory.build_agent_middlewares", return_value=[]),
        stores[0],
        stores[1],
    ):
        yield SimpleNamespace(store=store, graphs=graphs, values=values)


async def build(db, rt, agent_id, working_dir=None, search_params=None):
    """Run a turn's tool building as the execution service does it (load, commit, ``create_agent``).

    Returns the tools of every graph built: sub-agents first, in the order they are built, then the agent.
    """
    db.commit()
    db.expunge_all()
    agent = AgentExecutionRepository.get_agent_with_relationships(db, agent_id)
    db.commit()
    rt.graphs.clear()
    await agentTools.create_agent(agent, search_params=search_params, working_dir=working_dir)
    return [graph["tools"] for graph in rt.graphs]


def search_tools(tools):
    return [t for t in tools if t.name.startswith("search_")]


async def search(tool, query="q", **filters):
    return await tool.coroutine(query=query, **filters)
