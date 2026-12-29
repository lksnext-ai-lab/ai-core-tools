"""Conversation binding on the real database: concurrency, lock order against agent deletion (no deadlock)."""

from __future__ import annotations

import threading
import time
import uuid
from collections import Counter

import pytest
from db.database import SessionLocal
from models.agent import Agent
from models.conversation import Conversation, ConversationSource
from models.input_channel import InputChannel
from models.input_channel_runtime import InputChannelConversationLink
from repositories import input_channel_repository as repo_module
from repositories.input_channel_runtime_repository import (
    InputChannelRuntimeRepository as Repo,
)
from services.agent_service import AgentService
from services.conversation_service import ConversationService
from services.input_channels import purge
from services.input_channels.conversation_binding import bind_conversation
from services.input_channels.hashing import conversation_key_hash
from services.input_channels.identity import channel_user_context
from services.input_channels.runtime_errors import (
    ConversationBindCancelled,
    RuntimeBusyError,
)
from sqlalchemy import text

from tests.integration.input_channels.runtime_support import (
    EXT,
    bind,
    make_victim,
    run_in_threads,
    wait_for_lock_waiter,
)

pytestmark = pytest.mark.integration


def start_blocked(fn) -> threading.Thread:
    """Start ``fn`` in a thread and return once ``pg_locks`` shows it blocked on a lock."""
    worker = threading.Thread(target=fn)
    worker.start()
    wait_for_lock_waiter()
    assert worker.is_alive()
    return worker


def test_two_simultaneous_binds_of_a_new_conversation_create_one_conversation_and_one_link(
    world,
):
    results = run_in_threads([lambda: bind(world)] * 3)
    assert all(isinstance(r, int) for r in results), results
    assert len(set(results)) == 1
    s = SessionLocal()
    try:
        convs = s.query(Conversation).filter_by(input_channel_id=world["a"]).all()
        assert len(convs) == 1
        c = convs[0]
        assert (c.source, c.user_id, c.api_key_hash, c.title, c.agent_id) == (
            ConversationSource.INPUT_CHANNEL,
            None,
            None,
            None,
            world["agent"],
        )
        assert (
            s.query(InputChannelConversationLink)
            .filter_by(input_channel_id=world["a"])
            .count()
            == 1
        )
    finally:
        s.close()


def test_a_recovered_bind_returns_the_same_conversation(world):
    first = bind(world)
    assert bind(world) == first
    s = SessionLocal()
    assert s.query(Conversation).filter_by(input_channel_id=world["a"]).count() == 1
    s.close()


def test_two_external_conversations_get_two_conversations(world):
    assert bind(world, ext="19:one") != bind(world, ext="19:two")


def test_a_deleted_conversation_is_replaced_and_the_link_repaired(world):
    first = bind(world)
    s = SessionLocal()
    s.query(Conversation).filter_by(
        conversation_id=first
    ).delete()  # the link cascades away with it
    s.commit()
    s.close()
    second = bind(world)
    assert second != first
    s = SessionLocal()
    link = (
        s.query(InputChannelConversationLink)
        .filter_by(input_channel_id=world["a"])
        .one()
    )
    assert link.conversation_id == second
    s.close()


def test_changing_the_channel_agent_binds_a_new_conversation_and_keeps_the_old_one(
    world,
):
    first = bind(world)
    s = SessionLocal()
    s.query(InputChannel).filter_by(id=world["a"]).update({"agent_id": world["agent2"]})
    s.commit()
    s.close()
    second = bind(world)
    assert second != first
    s = SessionLocal()
    try:
        old, new = s.get(Conversation, first), s.get(Conversation, second)
        assert old is not None and old.agent_id == world["agent"]
        assert new.agent_id == world["agent2"]
        assert (
            s.query(InputChannelConversationLink)
            .filter_by(input_channel_id=world["a"])
            .count()
            == 2
        )
    finally:
        s.close()
    assert bind(world) == second  # and it is stable afterwards


def test_bind_for_a_deleted_channel_is_cancelled(world):
    s = SessionLocal()
    ch = s.get(InputChannel, world["b"])
    ctx, _ = channel_user_context(s, ch)
    s.expunge(ch)
    s.query(InputChannel).filter_by(id=world["b"]).delete()
    s.commit()
    with pytest.raises(ConversationBindCancelled):
        bind_conversation(
            s,
            channel=ch,
            conversation_key_hash=conversation_key_hash(world["b"], EXT),
            user_context=ctx,
        )
    s.close()


def test_bind_on_a_locked_channel_row_is_busy_not_hung(world, short_waits):
    holder = SessionLocal()
    try:
        holder.query(InputChannel).filter_by(id=world["a"]).with_for_update().one()
        with pytest.raises(RuntimeBusyError):
            bind(world)
    finally:
        holder.rollback()
        holder.close()
    s = SessionLocal()
    assert s.query(Conversation).filter_by(input_channel_id=world["a"]).count() == 0
    s.close()


def test_delete_agent_versus_bind_never_deadlocks(world, monkeypatch, tmp_path):
    """``delete_agent`` (Agent FOR UPDATE, then the channels) races ``bind_conversation`` (Agent KEY SHARE, channel
    KEY SHARE, thread FOR UPDATE, Conversation insert). Either the bind commits first and its conversation is purged
    with the agent, or it ends cleanly cancelled; never a 40P01 (reported as RuntimeBusyError) nor a leftover row."""
    monkeypatch.setenv("TMP_BASE_FOLDER", str(tmp_path))
    monkeypatch.setattr(repo_module, "LOCK_TIMEOUT", "20s")
    monkeypatch.setattr(purge, "LOCK_TIMEOUT", "20s")
    outcomes = Counter()
    for round_no in range(6):
        s = SessionLocal()
        agent = Agent(name=f"victim-{round_no}", app_id=world["app"])
        s.add(agent)
        s.flush()
        channel = InputChannel(
            public_id=str(uuid.uuid4()),
            app_id=world["app"],
            agent_id=agent.agent_id,
            provider_key="p_test",
            name=f"victim-{round_no}",
            public_config={},
            created_by=world["user"],
        )
        s.add(channel)
        s.commit()
        agent_id, channel_id = agent.agent_id, channel.id
        s.close()
        ids = {"a": channel_id}

        def deleter(agent_id=agent_id):
            s = SessionLocal()
            try:
                return AgentService().delete_agent(s, agent_id)
            finally:
                s.close()

        def binder(ids=ids, round_no=round_no):
            if round_no % 2:
                time.sleep(
                    0.02 * (round_no % 3)
                )  # shift the interleaving between rounds
            s = SessionLocal()
            try:
                ch = s.get(InputChannel, ids["a"])
                if ch is None:
                    raise ConversationBindCancelled
                ctx, _ = channel_user_context(s, ch)
                return bind_conversation(
                    s,
                    channel=ch,
                    conversation_key_hash=conversation_key_hash(ids["a"], EXT),
                    user_context=ctx,
                )
            finally:
                s.close()

        deleted, bound = run_in_threads([deleter, binder])
        assert deleted is True, deleted
        assert isinstance(bound, (int, ConversationBindCancelled)), repr(bound)
        outcomes[type(bound).__name__] += 1
        s = SessionLocal()
        try:
            assert s.query(Agent).filter_by(agent_id=agent_id).count() == 0
            assert s.query(InputChannel).filter_by(id=channel_id).count() == 0
            assert s.query(Conversation).filter_by(agent_id=agent_id).count() == 0
            assert (
                s.query(InputChannelConversationLink)
                .filter_by(agent_id=agent_id)
                .count()
                == 0
            )
        finally:
            s.close()
    assert sum(outcomes.values()) == 6


def test_bind_in_flight_blocks_delete_agent_which_then_purges_its_conversation(
    world, monkeypatch, tmp_path
):
    monkeypatch.setenv("TMP_BASE_FOLDER", str(tmp_path))
    monkeypatch.setattr(repo_module, "LOCK_TIMEOUT", "20s")
    monkeypatch.setattr(purge, "LOCK_TIMEOUT", "20s")
    agent_id, channel_id = make_victim(world, "inflight")
    key = conversation_key_hash(channel_id, EXT)
    binder = SessionLocal()
    result: dict = {}
    try:
        ch = binder.get(InputChannel, channel_id)
        ctx, _ = channel_user_context(binder, ch)
        # The bind transaction up to just before its commit: Agent KEY SHARE -> channel KEY SHARE -> thread FOR UPDATE.
        assert (
            Repo.lock_agent_share(binder, agent_id)
            and Repo.lock_channel_share(binder, channel_id) == agent_id
        )
        Repo.get_or_lock_thread(binder, channel_id, key)
        from services.conversation_service import ConversationService

        conv = ConversationService.create_conversation(
            binder,
            agent_id=agent_id,
            user_context=ctx,
            title=None,
            source=ConversationSource.INPUT_CHANNEL,
            auto_title=False,
            commit=False,
            input_channel_id=channel_id,
        )
        Repo.insert_link_if_absent(
            binder,
            channel_id=channel_id,
            agent_id=agent_id,
            key_hash=key,
            conversation_id=conv.conversation_id,
        )

        def delete_side():
            s = SessionLocal()
            try:
                result["deleted"] = AgentService().delete_agent(s, agent_id)
            except Exception as exc:  # noqa: BLE001
                result["error"] = exc
            finally:
                s.close()

        worker = start_blocked(delete_side)
        binder.commit()  # the bind wins: its conversation exists and must be purged with the agent
        worker.join(30)
        assert not worker.is_alive() and result == {"deleted": True}, result
    finally:
        binder.close()
    s = SessionLocal()
    try:
        assert s.query(Agent).filter_by(agent_id=agent_id).count() == 0
        assert s.query(Conversation).filter_by(agent_id=agent_id).count() == 0
        assert s.query(InputChannel).filter_by(id=channel_id).count() == 0
    finally:
        s.close()


def test_bind_after_the_agent_lock_ends_cancelled_not_deadlocked(world, monkeypatch):
    monkeypatch.setattr(repo_module, "LOCK_TIMEOUT", "20s")
    monkeypatch.setattr(purge, "LOCK_TIMEOUT", "20s")
    agent_id, channel_id = make_victim(world, "late")
    deleter = SessionLocal()
    result: dict = {}

    def bind_side():
        try:
            result["bound"] = bind({"a": channel_id}, channel="a")
        except Exception as exc:  # noqa: BLE001
            result["error"] = exc

    try:
        finalize = purge.purge_for_agent_in_transaction(
            deleter, agent_id
        )  # Agent FOR UPDATE, channels purged
        worker = start_blocked(bind_side)
        deleter.query(Agent).filter_by(agent_id=agent_id).delete()
        deleter.commit()
        finalize()
        worker.join(30)
        assert not worker.is_alive()
        assert isinstance(result.get("error"), ConversationBindCancelled), result
    finally:
        deleter.close()
    s = SessionLocal()
    assert s.query(Conversation).filter_by(agent_id=agent_id).count() == 0
    s.close()


def test_no_locks_or_rows_are_left_behind(world):
    """Smoke check of the teardown contract: no advisory or row locks held by idle sessions of this test DB user."""
    s = SessionLocal()
    try:
        idle = s.execute(
            text(
                "SELECT count(*) FROM pg_stat_activity WHERE state = 'idle in transaction' AND pid <> pg_backend_pid() AND datname = current_database()"
            )
        ).scalar()
    finally:
        s.close()
    assert idle == 0


def test_the_agent_lock_of_the_bind_makes_agent_deletion_wait_instead_of_deadlocking(
    world, monkeypatch, tmp_path
):
    """Deterministic: the bind has taken its locks and is about to insert the Conversation (which needs KEY SHARE
    on the agent) while the agent deletion's last purge (Agent FOR UPDATE, then channels) starts. With the bind's
    ``Agent FOR KEY SHARE`` taken first, the deletion waits on the AGENT row until the bind commits. Without it the
    deletion would hold the agent, wait on the channel the bind holds, and the bind's insert would wait on the
    agent: a deadlock (40P01)."""
    monkeypatch.setenv("TMP_BASE_FOLDER", str(tmp_path))
    monkeypatch.setattr(repo_module, "LOCK_TIMEOUT", "20s")
    monkeypatch.setattr(purge, "LOCK_TIMEOUT", "20s")
    agent_id, channel_id = make_victim(world, "ordered")
    at_insert, release = threading.Event(), threading.Event()
    original = ConversationService.create_conversation

    def paused(*args, **kwargs):
        at_insert.set()
        assert release.wait(30)
        return original(*args, **kwargs)

    monkeypatch.setattr(
        ConversationService, "create_conversation", staticmethod(paused)
    )
    out: dict = {}

    def bind_side():
        try:
            out["bound"] = bind({"a": channel_id})
        except Exception as exc:  # noqa: BLE001
            out["bind_error"] = exc

    def delete_side():
        s = SessionLocal()
        try:
            finalize = purge.purge_for_agent_in_transaction(s, agent_id)
            s.query(Agent).filter_by(agent_id=agent_id).delete()
            s.commit()
            finalize()
            out["deleted"] = True
        except Exception as exc:  # noqa: BLE001
            out["delete_error"] = exc
        finally:
            s.close()

    binder = threading.Thread(target=bind_side)
    binder.start()
    assert at_insert.wait(15)
    deleter = start_blocked(delete_side)
    release.set()
    binder.join(30)
    deleter.join(30)
    assert not binder.is_alive() and not deleter.is_alive()
    assert "delete_error" not in out and "bind_error" not in out, out
    assert isinstance(out["bound"], int) and out["deleted"] is True
    s = SessionLocal()
    try:
        assert s.query(Agent).filter_by(agent_id=agent_id).count() == 0
        assert (
            s.query(Conversation).filter_by(agent_id=agent_id).count() == 0
        )  # purged with the agent
        assert s.query(InputChannel).filter_by(id=channel_id).count() == 0
    finally:
        s.close()


def test_a_channel_reassigned_while_its_old_agent_is_deleted_retries_with_the_new_agent(
    world, monkeypatch
):
    """Item 11: the agent read by the bind vanishes before it can lock it; the channel now has another agent."""
    first_agent, channel_id = make_victim(world, "old-agent")
    s = SessionLocal()
    s.query(InputChannel).filter_by(id=channel_id).update({"agent_id": world["agent2"]})
    s.commit()
    s.close()
    reads = iter(
        [first_agent]
    )  # the first (stale) read returns the old agent, then the real value
    original = Repo.get_channel_agent_id

    def stale_then_real(db, cid):
        return next(reads, None) or original(db, cid)

    monkeypatch.setattr(Repo, "get_channel_agent_id", staticmethod(stale_then_real))
    s = SessionLocal()
    s.query(Agent).filter_by(agent_id=first_agent).delete()
    s.commit()
    s.close()
    conversation_id = bind({"a": channel_id})
    s = SessionLocal()
    try:
        assert s.get(Conversation, conversation_id).agent_id == world["agent2"]
    finally:
        s.close()
