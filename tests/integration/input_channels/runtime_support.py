"""Shared fixtures and helpers of the runtime (registry, guard, binding) integration tests.

Every scenario commits real rows through independent ``SessionLocal()`` sessions (threads) and removes them in the
fixture teardown; the savepoint-wrapped ``db`` fixture cannot show lock contention.
"""

from __future__ import annotations

import asyncio
import threading
import time
import uuid
from datetime import UTC, datetime

import pytest
from connectors.core.inbound_types import (
    ConversationKind,
    InboundEventKind,
    ParsedInbound,
)
from db.database import SessionLocal
from models.agent import Agent
from models.app import App
from models.conversation import Conversation
from models.input_channel import InputChannel
from models.input_channel_runtime import (
    InputChannelEvent,
)
from models.user import User
from repositories import input_channel_repository as repo_module
from repositories.input_channel_runtime_repository import (
    InputChannelRuntimeRepository as Repo,
)
from services.input_channels import event_registry as registry
from services.input_channels.attribution import AgentInput
from services.input_channels.conversation_binding import bind_conversation
from services.input_channels.conversation_guard import (
    conversation_guard,
)
from services.input_channels.event_registry import (
    RegisterFlags,
)
from services.input_channels.hashing import conversation_key_hash
from services.input_channels.identity import channel_user_context
from sqlalchemy import func, select, text

EXT = "19:conversation@thread.v2"
SECRET_TEXT = "known message text 4711"
NOW = datetime(2026, 1, 1, tzinfo=UTC)


# ------------------------------------------------------------------ fixtures


@pytest.fixture
def world(test_engine):
    """Committed User + App + Agent + two channels (``a`` and ``b``) of that agent; removed afterwards."""
    tag = uuid.uuid4().hex[:10]
    s = SessionLocal()
    user = User(
        email=f"reg-{tag}@mattin-test.com",
        name="Reg",
        is_active=True,
        platform_role="editor",
    )
    s.add(user)
    s.flush()
    app = App(
        name=f"Reg {tag}",
        slug=f"reg-{tag}",
        owner_id=user.user_id,
        agent_rate_limit=0,
        max_file_size_mb=10,
    )
    s.add(app)
    s.flush()
    agent = Agent(name="reg-agent", app_id=app.app_id)
    agent2 = Agent(name="reg-agent-2", app_id=app.app_id)
    s.add_all([agent, agent2])
    s.flush()
    ids = {
        "user": user.user_id,
        "app": app.app_id,
        "agent": agent.agent_id,
        "agent2": agent2.agent_id,
    }
    for name in ("a", "b"):
        ch = InputChannel(
            public_id=str(uuid.uuid4()),
            app_id=app.app_id,
            agent_id=agent.agent_id,
            provider_key="p_test",
            name=name,
            public_config={},
            created_by=user.user_id,
        )
        s.add(ch)
        s.flush()
        ids[name] = ch.id
    s.commit()
    s.close()
    yield ids
    cleaner = SessionLocal()
    try:
        cleaner.execute(select(func.set_config("lock_timeout", "10s", True)))
        cleaner.query(InputChannel).filter(InputChannel.app_id == ids["app"]).delete()
        cleaner.query(Conversation).filter(
            Conversation.agent_id.in_([ids["agent"], ids["agent2"]])
        ).delete()
        cleaner.query(Agent).filter(Agent.app_id == ids["app"]).delete()
        cleaner.query(App).filter(App.app_id == ids["app"]).delete()
        cleaner.query(User).filter(User.user_id == ids["user"]).delete()
        cleaner.commit()
    finally:
        cleaner.close()


@pytest.fixture
def short_waits(monkeypatch):
    monkeypatch.setattr(repo_module, "LOCK_TIMEOUT", "300ms")


def message(activity_id: str, ext: str = EXT) -> ParsedInbound:
    return ParsedInbound(
        kind=InboundEventKind.MESSAGE,
        ignore_reason=None,
        event_id=activity_id,
        external_conversation_id=ext,
        conversation_kind=ConversationKind.GROUP,
        addressed_to_bot=True,
        sender_id="sender-1",
        sender_display_name=None,
        external_tenant_id=None,
        text=SECRET_TEXT,
        attachment_count=0,
        reply_data={
            "service_url": "https://smba.trafficmanager.net/emea/",
            "conversation_id": ext,
        },
    )


def do_register(
    ids,
    activity_id,
    *,
    channel="a",
    ext=EXT,
    rate_limited=False,
    notice_window_s=60,
    flags=None,
    with_input=True,
    max_waiting=5,
    now=NOW,
):
    """Register in a fresh session (as a request would)."""
    s = SessionLocal()
    try:
        ch = s.get(InputChannel, ids[channel])
        return registry.register(
            s,
            channel=ch,
            message=message(activity_id, ext),
            agent_input=AgentInput(text=SECRET_TEXT, truncated=False)
            if with_input
            else None,
            flags=flags or RegisterFlags(),
            rate_limited=rate_limited,
            notice_window_s=notice_window_s,
            max_waiting=max_waiting,
            now=now,
        )
    finally:
        s.close()


def seed(ids, statuses, *, channel="a", ext=EXT):
    """Insert events directly (committed) with the given statuses in the thread of ``ext``; returns their ids."""
    s = SessionLocal()
    try:
        thread = Repo.get_or_lock_thread(
            s, ids[channel], conversation_key_hash(ids[channel], ext)
        )
        out = []
        for i, status in enumerate(statuses):
            eid = Repo.insert_event_if_absent(
                s,
                input_channel_id=ids[channel],
                thread_id=thread.id,
                event_key_hash=f"seed-{uuid.uuid4().hex}-{i}",
                action="run_agent",
                status=status,
                pending_text=SECRET_TEXT
                if status in ("queued", "running", "replying")
                else None,
                conversation_kind="group",
                correlation_id="c" * 16,
                received_at=NOW,
                **(
                    {"finished_at": NOW}
                    if status
                    in ("replied", "failed", "unknown", "discarded", "cancelled")
                    else {}
                ),
            )
            out.append(eid)
        s.commit()
        return out
    finally:
        s.close()


def row(event_id: int) -> InputChannelEvent:
    s = SessionLocal()
    try:
        ev = s.get(InputChannelEvent, event_id)
        s.expunge(ev)
        return ev
    finally:
        s.close()


def count_events(ids, channel="a") -> int:
    s = SessionLocal()
    try:
        return (
            s.query(InputChannelEvent).filter_by(input_channel_id=ids[channel]).count()
        )
    finally:
        s.close()


def run_in_threads(fns):
    """Run callables in parallel behind a barrier; returns their results (exceptions are returned, not raised)."""
    barrier = threading.Barrier(len(fns))
    results: list = [None] * len(fns)

    def runner(i, fn):
        try:
            barrier.wait(10)
            results[i] = fn()
        except Exception as exc:  # noqa: BLE001 - reported by the assertions
            results[i] = exc

    threads = [
        threading.Thread(target=runner, args=(i, fn)) for i, fn in enumerate(fns)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
        assert not t.is_alive()
    return results


def hold_guard(key_hash, started, release, marks, wait_s=10.0):
    async def main():
        async with conversation_guard(key_hash, wait_s=wait_s, poll_s=0.05):
            marks.append(("in", threading.get_ident(), time.monotonic()))
            started.set()
            await asyncio.get_running_loop().run_in_executor(None, release.wait, 10)
            marks.append(("out", threading.get_ident(), time.monotonic()))

    asyncio.run(main())


def advisory_locks_for(key_hash) -> int:
    from services.input_channels.conversation_guard import guard_key

    s = SessionLocal()
    try:
        key = guard_key(key_hash)
        return s.execute(
            text(
                "SELECT count(*) FROM pg_locks WHERE locktype='advisory' "
                "AND (classid::int::bit(32) || objid::int::bit(32))::bit(64)::bigint = :k"
            ),
            {"k": key},
        ).scalar()
    finally:
        s.close()


def bind(ids, *, channel="a", ext=EXT):
    s = SessionLocal()
    try:
        ch = s.get(InputChannel, ids[channel])
        ctx, _ = channel_user_context(s, ch)
        return bind_conversation(
            s,
            channel=ch,
            conversation_key_hash=conversation_key_hash(ch.id, ext),
            user_context=ctx,
        )
    finally:
        s.close()


def make_victim(world, name):
    s = SessionLocal()
    agent = Agent(name=name, app_id=world["app"])
    s.add(agent)
    s.flush()
    channel = InputChannel(
        public_id=str(uuid.uuid4()),
        app_id=world["app"],
        agent_id=agent.agent_id,
        provider_key="p_test",
        name=name,
        public_config={},
        created_by=world["user"],
    )
    s.add(channel)
    s.commit()
    out = (agent.agent_id, channel.id)
    s.close()
    return out


def wait_for_lock_waiter(timeout: float = 15.0) -> None:
    """Poll ``pg_locks`` until some other backend of this database waits for a lock (``granted = false``).

    Replaces fixed sleeps: the test continues only when the second transaction is provably blocked.
    """
    deadline = time.monotonic() + timeout
    s = SessionLocal()
    try:
        while time.monotonic() < deadline:
            waiting = s.execute(
                text(
                    "SELECT count(*) FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid "
                    "WHERE NOT l.granted AND a.datname = current_database() AND a.pid <> pg_backend_pid()"
                )
            ).scalar()
            s.rollback()
            if waiting:
                return
            time.sleep(0.02)
    finally:
        s.close()
    raise AssertionError("no backend is waiting for a lock")
