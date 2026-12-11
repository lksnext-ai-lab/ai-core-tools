"""Public webhook of the input channels, accepted side (AC-14 HTTP part, AC-23, AC-44, NFR-6, FR-15) (step_017)."""

from __future__ import annotations

import asyncio
import re
import time

import pytest
from db.database import SessionLocal
from models.input_channel import InputChannel
from repositories import input_channel_repository as repo_module
from services.input_channels import event_registry as registry
from services.input_channels import ingest, workflow_port
from services.input_channels.event_registry import cancel_queued_for_channel

from tests.integration.input_channels.turn_support import begin_event
from tests.integration.input_channels.webhook_support import (  # noqa: F401 - fixture
    CONVERSATION,
    NAME,
    REAL_IS_AVAILABLE,
    TEXT,
    capture_app_logs,
    hook,
    now,
)
from tests.support.connectors import teams_bot_fakes as tb

pytestmark = pytest.mark.integration

LEAKS = (TEXT, NAME, tb.SERVICE_URL, CONVERSATION, "29:sender-0123456789", "aad-object-0123456789", tb.TENANT_ID)


# ------------------------------------------------------------------ registration and the workflow port


def test_a_message_is_registered_committed_and_enqueued(hook):  # noqa: F811
    resp = hook.post()
    assert resp.status_code == 200 and resp.content == b""
    (event,) = hook.events()
    assert (event.action, event.status, event.pending_text) == ("run_agent", "queued", TEXT)
    assert event.enqueued_at is not None
    assert event.reply_ref["conversation_id"] == CONVERSATION
    (call,) = hook.enqueuer.calls
    assert call["event_id"] == event.id and call["channel_id"] == hook.channel_id
    assert call["event_key_hash"] == event.event_key_hash and call["notice"] is False
    assert isinstance(call["partition_key"], str) and len(call["partition_key"]) == 64
    assert hook.channel().last_event_at is not None


def test_duplicate_gives_200_one_row_and_the_same_hash_in_every_enqueue(hook):  # noqa: F811
    payload = hook.message()
    assert [hook.post(payload).status_code for _ in range(3)] == [200, 200, 200]
    (event,) = hook.events()
    calls = hook.enqueuer.calls
    assert len(calls) == 3  # a non-terminal duplicate re-enqueues (idempotent by workflow id)
    assert {c["event_key_hash"] for c in calls} == {event.event_key_hash}
    assert {c["event_id"] for c in calls} == {event.id}


def test_duplicate_of_a_terminal_event_is_not_enqueued_again(hook):  # noqa: F811
    payload = hook.message()
    assert hook.post(payload).status_code == 200
    (event,) = hook.events()
    s = SessionLocal()
    try:
        assert registry.finish(s, event.id, "cancelled", None, now())
    finally:
        s.close()
    assert hook.post(payload).status_code == 200
    assert len(hook.enqueuer.calls) == 1 and len(hook.events()) == 1


def test_processing_unavailable_is_503_and_registers_nothing(hook):  # noqa: F811
    hook.state["available"] = False
    resp = hook.post()
    assert (resp.status_code, resp.json()) == (503, {"detail": "Service Unavailable"})
    assert hook.events() == [] and hook.enqueuer.calls == []


def test_the_default_enqueuer_is_the_dbos_one_and_a_failing_enqueue_is_503(hook, monkeypatch):  # noqa: F811
    """step_019 replaced the "unavailable" stub: with no installed double the default enqueuer is the DBOS one
    (``scheduling.input_channel_turns.enqueue_event``). It is made to fail here (no dependence on whether DBOS is
    launched), and a failed enqueue is the retryable 503 with the row kept (FR-7.9)."""
    import scheduling.input_channel_turns as turns

    def failing(**_kwargs):
        raise RuntimeError("enqueue exploded")

    monkeypatch.setattr(turns, "enqueue_event", failing)
    workflow_port.set_event_enqueuer(None)  # the default
    assert workflow_port.get_event_enqueuer() is workflow_port._dbos_enqueuer
    payload = hook.message()
    resp = hook.post(payload)
    assert (resp.status_code, resp.json()) == (503, {"detail": "Service Unavailable"})
    (event,) = hook.events()
    assert (event.status, event.enqueued_at) == ("queued", None)
    workflow_port.set_event_enqueuer(hook.enqueuer)
    assert hook.post(payload).status_code == 200  # the platform's retry (a duplicate) is enqueued


def test_enqueue_failure_is_503_leaves_the_row_queued_and_the_retry_succeeds(hook):  # noqa: F811
    payload = hook.message()
    hook.enqueuer.fail = True
    resp = hook.post(payload)
    assert (resp.status_code, resp.json()) == (503, {"detail": "Service Unavailable"})
    assert TEXT not in resp.text
    (event,) = hook.events()
    assert (event.status, event.enqueued_at) == ("queued", None)
    assert hook.channel().last_event_at is None  # the dashboard marker is written only after a successful enqueue
    hook.enqueuer.fail = False
    assert hook.post(payload).status_code == 200
    (event,) = hook.events()
    assert event.enqueued_at is not None and len(hook.enqueuer.calls) == 1


def test_enqueuer_arguments_carry_only_ids_hashes_and_flags(hook):  # noqa: F811
    assert hook.post().status_code == 200
    assert hook.post(hook.message(text="")).status_code == 200  # a notice
    assert len(hook.enqueuer.calls) == 2
    for call in hook.enqueuer.calls:
        assert set(call) == {"event_id", "channel_id", "event_key_hash", "partition_key", "notice"}
        rendered = repr(call)
        assert not [leak for leak in LEAKS if leak in rendered]
        for key in ("event_key_hash", "partition_key"):
            assert call[key] is None or re.fullmatch(r"[0-9a-f]{64}", call[key])
    assert [c["partition_key"] is None for c in hook.enqueuer.calls] == [False, True]  # notices have no partition


def test_enqueue_failure_logs_only_the_exception_class(hook):  # noqa: F811
    hook.enqueuer.fail = True
    with capture_app_logs() as lines:
        assert hook.post().status_code == 503
    blob = "\n".join(lines)
    assert "RuntimeError" in blob and "outcome=enqueue_failed" in blob
    assert not [leak for leak in LEAKS if leak in blob]


def test_lock_timeout_on_the_channel_is_a_retryable_503_and_writes_nothing(hook, monkeypatch):  # noqa: F811
    monkeypatch.setattr(repo_module, "LOCK_TIMEOUT", "300ms")
    holder = SessionLocal()
    try:
        # What a purge or deletion holds: FOR UPDATE on the channel row conflicts with the ingestion's KEY SHARE.
        holder.query(InputChannel).filter_by(id=hook.channel_id).with_for_update().one()
        resp = hook.post()
    finally:
        holder.rollback()
        holder.close()
    assert (resp.status_code, resp.json()) == (503, {"detail": "Service Unavailable"})
    assert hook.events() == [] and hook.enqueuer.calls == []
    assert hook.post().status_code == 200  # once the lock is gone the platform's retry succeeds


# ------------------------------------------------------------------ notices that never run the agent


def test_empty_message_becomes_an_empty_message_notice(hook):  # noqa: F811
    assert hook.post(hook.message(text="")).status_code == 200
    (event,) = hook.events()
    assert (event.action, event.notice_key, event.pending_text) == ("notice", "empty_message", None)
    assert hook.enqueuer.calls[0]["notice"] is True


def test_attachment_only_message_becomes_an_attachments_only_notice(hook):  # noqa: F811
    attachments = [{"contentType": "image/png", "contentUrl": "https://example.test/a.png"}]
    assert hook.post(hook.message(text="", attachments=attachments)).status_code == 200
    (event,) = hook.events()
    assert (event.action, event.notice_key) == ("notice", "attachments_only")


def test_text_with_attachments_runs_the_agent_and_flags_them_ignored(hook):  # noqa: F811
    attachments = [{"contentType": "image/png", "contentUrl": "https://example.test/a.png"}]
    assert hook.post(hook.message(attachments=attachments)).status_code == 200
    (event,) = hook.events()
    assert (event.action, event.attachments_ignored) == ("run_agent", True)


# ------------------------------------------------------------------ AC-23: limits


def test_sender_limit_enqueues_no_agent_run_and_one_notice_per_window(hook):  # noqa: F811
    hook.configure(sender_rate_limit_per_minute=2)
    assert [hook.post().status_code for _ in range(6)] == [200] * 6
    events = hook.events()
    assert [(e.action, e.status) for e in events] == (
        [("run_agent", "queued")] * 2 + [("notice", "queued")] + [("notice", "discarded")] * 3
    )
    runs = [c for c in hook.enqueuer.calls if not c["notice"]]
    notices = [c for c in hook.enqueuer.calls if c["notice"]]
    assert len(runs) == 2 and len(notices) == 1
    assert events[2].notice_key == "rate_limited"
    assert all(e.pending_text is None and e.reply_ref is None for e in events[3:])


def test_channel_limit_applies_to_different_senders(hook):  # noqa: F811
    hook.configure(channel_rate_limit_per_minute=1)
    first = hook.message(**{"from": {"id": "29:a", "aadObjectId": "aad-a", "name": "A"}})
    second = hook.message(**{"from": {"id": "29:b", "aadObjectId": "aad-b", "name": "B"}})
    assert hook.post(first).status_code == 200 and hook.post(second).status_code == 200
    assert [c["notice"] for c in hook.enqueuer.calls] == [False, True]


def test_a_limited_sender_does_not_spend_the_channel_budget(hook):  # noqa: F811
    hook.configure(sender_rate_limit_per_minute=1, channel_rate_limit_per_minute=2)
    for _ in range(4):
        hook.post()
    other = hook.message(**{"from": {"id": "29:b", "aadObjectId": "aad-b", "name": "B"}})
    hook.post(other)
    runs = [c for c in hook.enqueuer.calls if not c["notice"]]
    assert len(runs) == 2  # the first sender's one message and the other sender's: the channel budget was intact


def test_platform_retries_of_one_message_never_spend_the_rate_budget(hook):  # noqa: F811
    hook.configure(sender_rate_limit_per_minute=2, channel_rate_limit_per_minute=2)
    payload = hook.message()
    assert [hook.post(payload).status_code for _ in range(6)] == [200] * 6
    (event,) = hook.events()
    assert event.action == "run_agent" and event.status == "queued"
    assert all(not c["notice"] for c in hook.enqueuer.calls)
    # Only the first delivery spent budget (1 of 2): exactly one further NEW message still runs the agent.
    assert [hook.post().status_code for _ in range(2)] == [200, 200]
    assert len([e for e in hook.events() if e.action == "run_agent"]) == 2
    assert [e.notice_key for e in hook.events() if e.action == "notice"] == ["rate_limited"]


def test_failed_registration_gives_the_rate_budget_back(hook, monkeypatch):  # noqa: F811
    from services.input_channels import rate_limits
    from services.rate_limit_service import rate_limit_service

    real = registry.register

    def charge_then_explode(db, **kwargs):
        kwargs["consume_rate_budget"]()
        raise ValueError("boom")

    monkeypatch.setattr(ingest.registry, "register", charge_then_explode)
    assert hook.post().status_code == 503
    sender = rate_limits.sender_key(hook.channel_id, "aad-object-0123456789")
    assert rate_limit_service._key_counts.get(sender, 0) == 0
    assert rate_limit_service._key_counts.get(rate_limits.channel_key(hook.channel_id), 0) == 0
    monkeypatch.setattr(ingest.registry, "register", real)
    hook.configure(sender_rate_limit_per_minute=1)
    assert hook.post().status_code == 200 and len(hook.enqueuer.calls) == 1  # the budget really was intact


def test_not_enough_time_left_for_registration_is_a_503_with_nothing_registered(hook, monkeypatch):  # noqa: F811
    monkeypatch.setattr(ingest, "REQUEST_DEADLINE_S", 0.2)
    resp = hook.post()
    assert resp.status_code == 503
    assert hook.events() == [] and hook.enqueuer.calls == []


def test_not_enough_time_left_to_enqueue_leaves_the_row_for_the_retry(hook, monkeypatch):  # noqa: F811
    payload = hook.message()
    original = ingest._Flow.remaining
    times = iter([10.0, 10.0, 0.1])  # verify clamp, before registration, before enqueue
    monkeypatch.setattr(ingest._Flow, "remaining", lambda self: next(times))
    resp = hook.post(payload)
    assert resp.status_code == 503 and hook.enqueuer.calls == []
    (event,) = hook.events()
    assert (event.status, event.enqueued_at) == ("queued", None)
    monkeypatch.setattr(ingest._Flow, "remaining", original)
    assert hook.post(payload).status_code == 200 and len(hook.enqueuer.calls) == 1


# ------------------------------------------------------------------ poison input and unexpected failures


def test_nul_characters_in_the_text_do_not_poison_the_message(hook):  # noqa: F811
    assert hook.post(hook.message(text="a\u0000b")).status_code == 200
    (event,) = hook.events()
    assert event.pending_text == "ab"


def test_unexpected_registration_error_is_a_generic_503_with_only_the_class_logged(hook, monkeypatch):  # noqa: F811
    def explode(db, **kwargs):
        raise ValueError("database refused " + TEXT)

    monkeypatch.setattr(ingest.registry, "register", explode)
    with capture_app_logs() as lines:
        resp = hook.post()
    assert (resp.status_code, resp.json()) == (503, {"detail": "Service Unavailable"})
    blob = "\n".join(lines)
    assert "ValueError" in blob and "outcome=error" in blob and TEXT not in blob
    assert hook.events() == []


# ------------------------------------------------------------------ FR-15 logs and NFR-6 latency


def test_logs_have_an_outcome_and_never_message_data(hook):  # noqa: F811
    token = tb.make_token()
    with capture_app_logs() as lines:
        hook.post(token=token)
        hook.post(token="not.a.jwt")
        hook.post(hook.message(tenant=tb.OTHER_TENANT_ID), token=token)
    events = [line for line in lines if "input_channel.event" in line]
    outcomes = [re.search(r"outcome=(\w+)", line).group(1) for line in events]
    assert outcomes == ["accepted", "rejected_auth", "rejected_access"]
    blob = "\n".join(lines)
    assert token not in blob and "not.a.jwt" not in blob
    assert not [leak for leak in LEAKS if leak in blob]
    assert "Bearer" not in blob and tb.SECRET not in blob
    assert re.search(r"event_hash=[0-9a-f]{12}\b", events[0])
    assert "error_code=AUTH_REJECTED" in events[1] and "error_code=ACCESS_DENIED" in events[2]


def test_response_time_with_cached_keys_is_well_below_two_seconds(hook):  # noqa: F811
    assert hook.post().status_code == 200  # warms the key cache
    started = time.monotonic()
    assert hook.post().status_code == 200
    assert time.monotonic() - started < 2.0


# ------------------------------------------------------------------ last_event_at is throttled


def test_last_event_at_is_written_once_per_interval(hook):  # noqa: F811
    hook.post()
    first = hook.channel().last_event_at
    assert first is not None
    hook.post()
    assert hook.channel().last_event_at == first
    old = first.replace(year=first.year - 1)
    hook.update_channel(last_event_at=old)
    hook.post()
    assert hook.channel().last_event_at > old


# ------------------------------------------------------------------ disable race (documents step_019's duty)


def test_message_read_before_a_concurrent_disable_stays_queued_on_a_disabled_channel(hook, monkeypatch):  # noqa: F811
    """The channel was enabled when the request read it; a disable that commits (and cancels the queued events)
    before the registration leaves the new event ``queued``. The event start (``turn_processor.begin_event``) sees
    the disabled channel and cancels it without running the agent or replying (step_018)."""
    real = registry.register

    def disable_then_register(db, **kwargs):
        s = SessionLocal()
        try:
            hook.update_channel(enabled=False)
            cancel_queued_for_channel(s, hook.channel_id)
            s.commit()
        finally:
            s.close()
        return real(db, **kwargs)

    monkeypatch.setattr(ingest.registry, "register", disable_then_register)
    assert hook.post().status_code == 200
    (event,) = hook.events()
    assert event.status == "queued" and event.action == "run_agent"
    assert hook.channel().enabled is False
    # From now on the address is a uniform 404 and nothing else is registered.
    monkeypatch.setattr(ingest.registry, "register", real)
    assert hook.post().status_code == 404
    assert len(hook.events()) == 1
    # The workflow's first step closes the gap: stop, and the event becomes cancelled with its text cleared.
    assert asyncio.run(begin_event(event.id)).action == "stop"
    (cancelled,) = hook.events()
    assert cancelled.status == "cancelled" and cancelled.finished_at is not None
    assert (cancelled.pending_text, cancelled.pending_reply, cancelled.reply_ref) == (None, None, None)
    assert asyncio.run(begin_event(event.id)).action == "stop"  # reentrant
