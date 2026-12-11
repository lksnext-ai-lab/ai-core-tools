"""Shared fixture and helpers of the public webhook tests (step_017).

Real PostgreSQL with COMMITTED rows (the ingestion commits through its own sessions, so the savepoint-wrapped
``db`` fixture cannot be used), the real ``teams_bot`` provider, Microsoft's key endpoints simulated by
``MicrosoftFake`` and an injected event enqueuer double. The app lifespan is not run.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest
from connectors.registry import find_input_provider
from db.database import SessionLocal
from fastapi.testclient import TestClient
from main import app as fastapi_app
from models.agent import Agent
from models.app import App
from models.input_channel import InputChannel
from models.input_channel_runtime import InputChannelEvent
from models.user import User
from routers.public.v1.input_channel_events import get_ingest_cfg
from services.input_channels import workflow_port
from services.input_channels.runtime_state import reset_runtime_after_shutdown
from services.rate_limit_service import rate_limit_service
from sqlalchemy import func, select
from utils.input_channels_config import InputChannelsConfig, get_input_channels_config

from tests.support.connectors import teams_bot_fakes as tb
from tests.unit.connectors.conformance.env import make_env
from tests.unit.connectors.conformance.kits.teams_bot import TeamsBotKit

REAL_IS_AVAILABLE = workflow_port.is_available  # captured before any fixture patches it

TEXT = "webhook message text 8842"
NAME = "Ann"
CONVERSATION = "a:conversation-0123456789"


class Enqueuer:
    """Doble of the workflow port: records every call; ``fail`` makes it raise (with a message that must not leak)."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.fail = False

    def __call__(self, **kwargs) -> str:
        if self.fail:
            raise RuntimeError("enqueue exploded with text " + TEXT)
        self.calls.append(kwargs)
        return f"input-channel-event-{kwargs['channel_id']}-{kwargs['event_key_hash']}"


class Hook:
    def __init__(self, ids, client, enqueuer, env, kit, state, cfg_holder):
        self.ids = ids
        self.client = client
        self.enqueuer = enqueuer
        self.env = env
        self.kit = kit
        self.fake = kit.fake
        self.state = state
        self.cfg_holder = cfg_holder
        self.seen = env.mock_http(lambda r: self.fake.handle(r) or httpx.Response(599))

    @property
    def public_id(self) -> str:
        return self.ids["public_id"]

    @property
    def channel_id(self) -> int:
        return self.ids["channel"]

    def configure(self, **over) -> InputChannelsConfig:
        self.cfg_holder["cfg"] = dataclasses.replace(self.cfg_holder["cfg"], **over)
        return self.cfg_holder["cfg"]

    def post(
        self,
        payload: dict | bytes | None = None,
        *,
        token: str | None = None,
        headers: dict | None = None,
        public_id: str | None = None,
    ) -> httpx.Response:
        body = (
            payload
            if isinstance(payload, bytes)
            else json.dumps(payload if payload is not None else self.message()).encode()
        )
        hdrs = {"Content-Type": "application/json", **(headers or {})}
        if token is not False and "Authorization" not in hdrs:
            hdrs["Authorization"] = f"Bearer {token or tb.make_token()}"
        return self.client.post(
            f"/public/v1/channels/{public_id or self.public_id}/events",
            content=body,
            headers=hdrs,
        )

    @staticmethod
    def message(**over) -> dict:
        over.setdefault("activity_id", f"act-{uuid.uuid4().hex}")
        over.setdefault("text", TEXT)
        over.setdefault("conversation", CONVERSATION)
        return tb.activity(**over)

    def events(self) -> list[InputChannelEvent]:
        s = SessionLocal()
        try:
            rows = list(
                s.execute(
                    select(InputChannelEvent)
                    .where(InputChannelEvent.input_channel_id == self.channel_id)
                    .order_by(InputChannelEvent.id)
                ).scalars()
            )
            s.expunge_all()
            return rows
        finally:
            s.close()

    def channel(self) -> InputChannel:
        s = SessionLocal()
        try:
            ch = s.get(InputChannel, self.channel_id)
            s.expunge(ch)
            return ch
        finally:
            s.close()

    def add_channel(self, name: str = "second-channel") -> str:
        """A second enabled channel of the same agent; returns its public id (removed with the App)."""
        s = SessionLocal()
        try:
            first = s.get(InputChannel, self.channel_id)
            second = InputChannel(
                public_id=str(uuid.uuid4()),
                app_id=first.app_id,
                agent_id=first.agent_id,
                provider_key=first.provider_key,
                name=name,
                public_config=first.public_config,
                credentials=first.credentials,
                created_by=first.created_by,
            )
            s.add(second)
            s.commit()
            return second.public_id
        finally:
            s.close()

    def update_channel(self, **values) -> None:
        s = SessionLocal()
        try:
            s.query(InputChannel).filter_by(id=self.channel_id).update(values)
            s.commit()
        finally:
            s.close()


@pytest.fixture
def hook(test_engine, monkeypatch):
    tag = uuid.uuid4().hex[:10]
    s = SessionLocal()
    user = User(email=f"hook-{tag}@mattin-test.com", name="Hook", is_active=True, platform_role="editor")
    s.add(user)
    s.flush()
    app = App(name=f"Hook {tag}", slug=f"hook-{tag}", owner_id=user.user_id, agent_rate_limit=0, max_file_size_mb=10)
    s.add(app)
    s.flush()
    agent = Agent(name="hook-agent", app_id=app.app_id)
    s.add(agent)
    s.flush()
    env = make_env(monkeypatch)
    kit = TeamsBotKit()
    kit.install(env)
    example = find_input_provider("teams_bot").example_channel()
    channel = InputChannel(
        public_id=str(uuid.uuid4()),
        app_id=app.app_id,
        agent_id=agent.agent_id,
        provider_key="teams_bot",
        name="hook-channel",
        public_config=example.public_config,
        credentials=example.credentials,
        created_by=user.user_id,
    )
    s.add(channel)
    s.flush()
    ids = {
        "user": user.user_id,
        "app": app.app_id,
        "agent": agent.agent_id,
        "channel": channel.id,
        "public_id": channel.public_id,
    }
    s.commit()
    s.close()

    rate_limit_service.reset_for_tests()
    # Pin the limiters' one-minute window: a minute rollover in the middle of a test cannot reset a counter.
    frozen = time.monotonic()
    monkeypatch.setattr(
        "services.rate_limit_service.time",
        SimpleNamespace(monotonic=lambda: frozen, time=time.time),
    )
    cfg_holder = {"cfg": dataclasses.replace(get_input_channels_config(), enabled=True)}
    fastapi_app.dependency_overrides[get_ingest_cfg] = lambda: cfg_holder["cfg"]
    enqueuer = Enqueuer()
    workflow_port.set_event_enqueuer(enqueuer)
    # A test that ran the app lifespan (the ``client`` fixture) left enqueues, the guard pool and the turn
    # workflows closed: back to start-up state, through the same function the application's start-up calls.
    reset_runtime_after_shutdown()
    state = {"available": True}
    monkeypatch.setattr(workflow_port, "is_available", lambda: state["available"])
    yield Hook(ids, TestClient(fastapi_app), enqueuer, env, kit, state, cfg_holder)

    fastapi_app.dependency_overrides.pop(get_ingest_cfg, None)
    workflow_port.set_event_enqueuer(None)
    rate_limit_service.reset_for_tests()
    cleaner = SessionLocal()
    try:
        cleaner.execute(select(func.set_config("lock_timeout", "10s", True)))
        cleaner.query(InputChannel).filter(InputChannel.app_id == ids["app"]).delete()
        cleaner.query(Agent).filter(Agent.app_id == ids["app"]).delete()
        cleaner.query(App).filter(App.app_id == ids["app"]).delete()
        cleaner.query(User).filter(User.user_id == ids["user"]).delete()
        cleaner.commit()
    finally:
        cleaner.close()


def now() -> datetime:
    return datetime.now(UTC)


@contextmanager
def capture_app_logs() -> Iterator[list[str]]:
    """Every record the application loggers handle (``Logger.callHandlers``, so non-propagating loggers too).

    SQLAlchemy engine records are skipped: at DEBUG they echo statement parameters, which is what an operator
    turns on deliberately (a platform-level ``hide_parameters`` is a tracked follow-up), not what this code logs.
    """
    lines: list[str] = []
    original = logging.Logger.callHandlers

    def call_handlers(logger: logging.Logger, record: logging.LogRecord) -> None:
        if not record.name.startswith("sqlalchemy"):
            lines.append(logging.Formatter().format(record))
        original(logger, record)

    logging.Logger.callHandlers = call_handlers  # type: ignore[method-assign]
    try:
        yield lines
    finally:
        logging.Logger.callHandlers = original  # type: ignore[method-assign]
