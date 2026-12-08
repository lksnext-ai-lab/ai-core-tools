"""RemoteAgentCall: one A2A tool invocation end to end, with fake adapter / store / resolver / materializer."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace

import pytest
from services.a2a_client import remote_call as rc
from services.a2a_client.codes import A2AErrorCode as C
from services.a2a_client.codes import SkipReason
from services.a2a_client.continuity import ContinuityState
from services.a2a_client.incoming_files import TurnReceiveBudget
from services.a2a_client.outgoing_files import OutgoingFilesRejected
from services.a2a_client.remote_call import A2ATurnContext, RemoteAgentCall
from services.a2a_client.types import (
    A2AConnectionSpec,
    AgentCardInfo,
    MaterializeReport,
    OutgoingFile,
    RemoteFilePart,
    RemoteOutcome,
    RemoteState,
)
from utils.a2a_client_config import get_a2a_client_config

CFG = replace(
    get_a2a_client_config(),
    enabled=True,
    max_hops=5,
    call_timeout_s=30.0,
    cancel_timeout_s=5.0,
    max_concurrent_calls=0,
    max_result_chars=5000,
)
SECRET_TEXT = "TOPSECRET-MESSAGE-BODY"


@pytest.fixture(autouse=True)
def _logs(caplog):
    caplog.set_level(logging.INFO)
    rc.logger.addHandler(caplog.handler)
    rc.logger.setLevel(logging.INFO)
    yield
    rc.logger.removeHandler(caplog.handler)


def make_spec(**kw) -> A2AConnectionSpec:
    base = {
        "connection_id": 11,
        "app_id": 1,
        "name": "Remote",
        "tool_name": "a2a_remote",
        "card_info": AgentCardInfo(name="Remote"),
        "rpc_url": "https://agent.example.com/rpc",
        "rpc_binding": "JSONRPC",
        "send_files_enabled": True,
        "verified": True,
    }
    base.update(kw)
    return A2AConnectionSpec(**base)


def make_turn(cfg=CFG, **kw) -> A2ATurnContext:
    base = {
        "app_id": 1,
        "root_agent_id": 7,
        "conversation_id": 3,
        "continuity_enabled": True,
        "user_context": {"user_id": 1},
        "working_dir": None,
        "hop": 0,
        "receive_budget": TurnReceiveBudget(cfg),
    }
    base.update(kw)
    return A2ATurnContext(**base)


def done(**kw) -> RemoteOutcome:
    base = {
        "state": RemoteState.COMPLETED,
        "task_id": "t1",
        "context_id": "c1",
        "texts": ("hello",),
    }
    base.update(kw)
    return RemoteOutcome(**base)


class FakeAdapter:
    def __init__(self, *outcomes, delay=0.0, events=None, delays=None):
        self.delays = list(delays or [])
        self.outcomes = list(outcomes)
        self.calls: list = []
        self.delay = delay
        self.events = events if events is not None else []
        self.active = 0
        self.max_active = 0

    async def send(self, spec, msg, *, deadline_s):
        self.calls.append((spec, msg, deadline_s))
        self.events.append("send_start")
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            delay = self.delays.pop(0) if self.delays else self.delay
            if delay:
                await asyncio.sleep(delay)
        finally:
            self.active -= 1
        self.events.append("send_end")
        return self.outcomes.pop(0) if len(self.outcomes) > 1 else self.outcomes[0]


class FakeStore:
    def __init__(self, state=None):
        self.state = state
        self.ops: list = []

    async def get(self, agent_id, conversation_id, connection_id):
        self.ops.append(("get", agent_id, conversation_id, connection_id))
        return self.state

    async def save(
        self,
        agent_id,
        conversation_id,
        connection_id,
        context_id,
        pending_task_id=None,
        expected_session_id=None,
    ):
        self.ops.append(
            (
                "save",
                agent_id,
                conversation_id,
                connection_id,
                context_id,
                pending_task_id,
                expected_session_id,
            )
        )
        self.state = ContinuityState(context_id, pending_task_id)
        return True

    async def clear(self, agent_id, conversation_id, connection_id):
        self.ops.append(("clear", agent_id, conversation_id, connection_id))
        self.state = None
        return True


class FakeResolver:
    def __init__(self, files=None, reject=None, events=None):
        self.events = events if events is not None else []
        self.files = files if files is not None else []
        self.reject = reject
        self.calls: list = []

    async def resolve(self, refs, **kw):
        self.calls.append((refs, kw))
        self.events.append("resolve")
        if self.reject:
            raise OutgoingFilesRejected(self.reject)
        return self.files


class FakeMaterializer:
    def __init__(
        self,
        report=None,
        events=None,
        delay=0.0,
        delays=None,
        raises=None,
        on_call=None,
    ):
        self.delays = list(delays or [])
        self.raises = raises
        self.on_call = on_call
        self.report = report or MaterializeReport()
        self.calls: list = []
        self.events = events if events is not None else []
        self.delay = delay

    async def materialize(self, parts, **kw):
        self.calls.append((parts, kw))
        self.events.append("mat_start")
        if self.on_call:
            self.on_call()
        delay = self.delays.pop(0) if self.delays else self.delay
        if delay:
            await asyncio.sleep(delay)
        if self.raises:
            raise self.raises
        self.events.append("mat_end")
        return self.report


def make_call(adapter, store=None, resolver=None, materializer=None, cfg=CFG):
    return RemoteAgentCall(
        adapter,
        store or FakeStore(),
        resolver or FakeResolver(),
        materializer or FakeMaterializer(),
        cfg,
    )


def run(call, spec=None, turn=None, message="hi", files=None, **kw):
    return asyncio.run(
        call.run(spec or make_spec(), turn or make_turn(), message, files or [], **kw)
    )


def call_records(caplog):
    return [r for r in caplog.records if r.getMessage().startswith("a2a.client.call")]


# ------------------------------------------------------------------ continuity


def test_input_required_stores_pending_then_next_call_sends_it_then_completion_clears():
    store = FakeStore()
    adapter = FakeAdapter(
        done(
            state=RemoteState.INPUT_REQUIRED,
            task_id="t9",
            context_id="c9",
            status_text="which city?",
        ),
        done(task_id="t9", context_id="c9"),
    )
    call = make_call(adapter, store)
    turn = make_turn(expected_session_id="sess-1")
    out = run(call, turn=turn)
    assert "needs more input" in out
    assert store.state == ContinuityState("c9", "t9")
    out = run(call, turn=turn)
    assert "hello" in out
    msg = adapter.calls[1][1]
    assert (msg.context_id, msg.task_id) == ("c9", "t9")
    assert store.state == ContinuityState("c9", None)
    saves = [op for op in store.ops if op[0] == "save"]
    assert [s[5] for s in saves] == ["t9", None]


def test_message_reply_stores_context_only():
    store = FakeStore()
    adapter = FakeAdapter(done(state=RemoteState.MESSAGE, task_id="", context_id="cm"))
    run(make_call(adapter, store))
    assert store.state == ContinuityState("cm", None)


def test_no_memory_turn_never_touches_store_and_sends_fresh_context():
    store = FakeStore(ContinuityState("old", "oldt"))
    adapter = FakeAdapter(done())
    call = make_call(adapter, store)
    turn = make_turn(continuity_enabled=False)
    run(call, turn=turn)
    run(call, turn=turn)
    assert store.ops == []
    for _, msg, _ in adapter.calls:
        assert (msg.context_id, msg.task_id) == (None, None)


def test_keys_come_from_turn_context_and_session_fence_is_passed():
    store = FakeStore()
    adapter = FakeAdapter(done())
    run(make_call(adapter, store), turn=make_turn(expected_session_id="s-42"))
    assert store.ops[0] == ("get", 7, 3, 11)
    save = next(op for op in store.ops if op[0] == "save")
    assert save[1:4] == (7, 3, 11) and save[6] == "s-42"


def test_context_rejected_retries_once_without_ids_and_replaces_row():
    store = FakeStore(ContinuityState("stale", "stalet"))
    adapter = FakeAdapter(
        RemoteOutcome(state=RemoteState.ERROR, error_code=C.A2A_CONTEXT_REJECTED),
        done(context_id="fresh"),
    )
    out = run(make_call(adapter, store))
    assert "hello" in out
    assert len(adapter.calls) == 2
    first, second = adapter.calls[0][1], adapter.calls[1][1]
    assert (first.context_id, first.task_id) == ("stale", "stalet")
    assert (second.context_id, second.task_id) == (None, None)
    assert [op[0] for op in store.ops] == ["get", "clear", "save"]
    assert store.state == ContinuityState("fresh", None)


def test_context_rejected_without_stored_ids_is_not_retried():
    adapter = FakeAdapter(
        RemoteOutcome(state=RemoteState.ERROR, error_code=C.A2A_CONTEXT_REJECTED)
    )
    out = run(make_call(adapter, FakeStore()))
    assert len(adapter.calls) == 1 and C.A2A_CONTEXT_REJECTED.value in out


def test_error_with_task_id_never_stores_pending_and_clears_a_stale_one():
    store = FakeStore(ContinuityState("c1", "t-old"))
    adapter = FakeAdapter(
        RemoteOutcome(
            state=RemoteState.ERROR,
            task_id="t-new",
            context_id="c1",
            error_code=C.A2A_PROTOCOL_ERROR,
        )
    )
    run(make_call(adapter, store))
    saves = [op for op in store.ops if op[0] == "save"]
    assert saves and all(s[5] is None for s in saves)
    assert store.state == ContinuityState("c1", None)


def test_transport_failure_leaves_stored_state_untouched():
    store = FakeStore(ContinuityState("c1", "t1"))
    adapter = FakeAdapter(
        RemoteOutcome(state=RemoteState.ERROR, error_code=C.A2A_UNREACHABLE)
    )
    run(make_call(adapter, store))
    assert [op[0] for op in store.ops] == ["get"]


def test_same_key_calls_are_serialized():
    adapter = FakeAdapter(done(), delay=0.05)
    call = make_call(adapter, FakeStore())
    spec, turn = make_spec(), make_turn()

    async def both():
        await asyncio.gather(
            call.run(spec, turn, "a", []), call.run(spec, turn, "b", [])
        )

    asyncio.run(both())
    assert adapter.max_active == 1 and len(adapter.calls) == 2


def test_different_connections_are_not_serialized():
    adapter = FakeAdapter(done(), delay=0.05)
    call = make_call(adapter, FakeStore())
    turn = make_turn()

    async def both():
        await asyncio.gather(
            call.run(make_spec(connection_id=1), turn, "a", []),
            call.run(make_spec(connection_id=2), turn, "b", []),
        )

    asyncio.run(both())
    assert adapter.max_active == 2


# ---------------------------------------------------------------- failure codes


def test_timeout_outcome_renders_a2a_timeout_and_turn_continues():
    adapter = FakeAdapter(
        RemoteOutcome(state=RemoteState.TIMEOUT, error_code=C.A2A_TIMEOUT)
    )
    out = run(make_call(adapter))
    assert C.A2A_TIMEOUT.value in out


@pytest.mark.parametrize(
    "code", [C.A2A_AUTH_FAILED, C.A2A_UNREACHABLE, C.A2A_PROTOCOL_ERROR]
)
def test_error_codes_are_rendered(code):
    adapter = FakeAdapter(RemoteOutcome(state=RemoteState.ERROR, error_code=code))
    assert code.value in run(make_call(adapter))


def test_unexpected_exception_becomes_a_string_and_is_logged_by_class_only(caplog):
    class Boom(FakeAdapter):
        async def send(self, *a, **k):
            raise RuntimeError("secret-detail-http://x/?key=abc")

    out = run(make_call(Boom(done())))
    assert C.A2A_PROTOCOL_ERROR.value in out
    (rec,) = call_records(caplog)
    assert rec.error_class == "RuntimeError" and "secret-detail" not in caplog.text


# ---------------------------------------------------------------------- hop / kill


def test_hop_limit_makes_no_adapter_call_and_reads_no_files():
    adapter, resolver = FakeAdapter(done()), FakeResolver()
    out = run(
        make_call(adapter, resolver=resolver), turn=make_turn(hop=5), files=["a.txt"]
    )
    assert C.A2A_HOP_LIMIT.value in out
    assert adapter.calls == [] and resolver.calls == []


def test_send_hop_is_turn_hop_plus_one():
    adapter = FakeAdapter(done())
    run(make_call(adapter), turn=make_turn(hop=4))
    assert adapter.calls[0][1].hop == 5


def test_max_hops_zero_refuses_even_hop_zero():
    adapter = FakeAdapter(done())
    out = run(make_call(adapter, cfg=replace(CFG, max_hops=0)))
    assert C.A2A_HOP_LIMIT.value in out and adapter.calls == []


def test_kill_switch_at_call_time():
    adapter = FakeAdapter(done())
    out = run(make_call(adapter, cfg=replace(CFG, enabled=False)))
    assert C.A2A_CLIENT_DISABLED.value in out and adapter.calls == []


# ------------------------------------------------------------------------ files


def test_file_problem_makes_no_adapter_call_and_lists_the_reference():
    adapter = FakeAdapter(done())
    resolver = FakeResolver(reject=[("a.pdf", C.A2A_FILE_NOT_FOUND)])
    out = run(make_call(adapter, resolver=resolver), files=["a.pdf"])
    assert C.A2A_FILE_NOT_FOUND.value in out and "a.pdf" in out
    assert adapter.calls == []


def test_files_on_a_no_files_connection_are_rejected_without_network():
    adapter, resolver = FakeAdapter(done()), FakeResolver()
    out = run(
        make_call(adapter, resolver=resolver),
        spec=make_spec(send_files_enabled=False),
        files=["a.txt"],
    )
    assert C.A2A_FILE_REJECTED.value in out
    assert adapter.calls == [] and resolver.calls == []


def test_resolver_receives_turn_facts_and_files_are_sent():
    adapter = FakeAdapter(done())
    resolver = FakeResolver(files=[OutgoingFile("a.txt", "text/plain", b"xyz")])
    turn = make_turn(
        user_context={"user_id": 9},
        working_dir="/w",
        pre_turn_output=frozenset({"old"}),
    )
    run(make_call(adapter, resolver=resolver), turn=turn, files=["a.txt"])
    refs, kw = resolver.calls[0]
    assert refs == ["a.txt"] and kw["root_agent_id"] == 7 and kw["conversation_id"] == 3
    assert kw["user_context"] == {"user_id": 9} and kw["pre_turn_output"] == frozenset(
        {"old"}
    )
    assert adapter.calls[0][1].files[0].data == b"xyz"


def test_files_with_input_required_are_saved_listed_and_continuity_stored():
    store = FakeStore()
    adapter = FakeAdapter(
        done(
            state=RemoteState.INPUT_REQUIRED,
            task_id="t5",
            context_id="c5",
            files=(RemoteFilePart(name="r.csv", media_type="text/csv", raw=b"1,2"),),
        )
    )
    mat = FakeMaterializer(MaterializeReport(saved=[("r.csv", "text/csv", 3)]))
    out = run(
        make_call(adapter, store, materializer=mat), turn=make_turn(working_dir="/w")
    )
    assert "r.csv" in out and "needs more input" in out
    assert store.state == ContinuityState("c5", "t5")
    parts, kw = mat.calls[0]
    assert (
        len(parts) == 1
        and kw["working_dir"] == "/w"
        and kw["tool_name"] == "a2a_remote"
    )


def test_receive_budget_is_capped_by_the_remaining_call_time():
    mat = FakeMaterializer()
    adapter = FakeAdapter(done(files=(RemoteFilePart(name="r", raw=b"x"),)))
    cfg = replace(CFG, receive_time_budget_s=1000.0, call_timeout_s=20.0)
    run(make_call(adapter, materializer=mat, cfg=cfg), turn=make_turn(cfg))
    import time

    kw = mat.calls[0][1]
    assert kw["deadline"] - time.monotonic() <= 20.0


# ------------------------------------------------------------- deadline / limits


def test_send_deadline_reserves_the_cancel_time():
    adapter = FakeAdapter(done())
    run(make_call(adapter))
    deadline_s = adapter.calls[0][2]
    reserved = CFG.cancel_timeout_s + rc.CLEANUP_MARGIN_S
    assert (
        CFG.call_timeout_s - reserved - 1.0
        < deadline_s
        <= CFG.call_timeout_s - reserved
    )


def test_send_deadline_has_a_floor():
    adapter = FakeAdapter(done())
    cfg = replace(CFG, call_timeout_s=2.0, cancel_timeout_s=5.0)
    run(make_call(adapter, cfg=cfg))
    assert adapter.calls[0][2] == rc.MIN_SEND_DEADLINE_S


def test_send_is_not_wrapped_in_an_outer_timeout():
    # The adapter outlives the call budget (it bounds itself and may spend cancel_timeout_s extra): its
    # outcome must still be returned, not replaced by an outer timeout.
    cfg = replace(CFG, call_timeout_s=0.3, cancel_timeout_s=0.1)
    adapter = FakeAdapter(done(texts=("late but fine",)), delay=0.5)
    out = run(make_call(adapter, cfg=cfg), turn=make_turn(cfg))
    assert "late but fine" in out


def test_semaphore_is_held_across_send_and_materialize():
    events: list[str] = []
    cfg = replace(CFG, max_concurrent_calls=1)
    adapter = FakeAdapter(
        done(files=(RemoteFilePart(name="r", raw=b"x"),)), delay=0.01, events=events
    )
    mat = FakeMaterializer(events=events, delay=0.02)
    call = make_call(adapter, materializer=mat, cfg=cfg)
    turn = make_turn(cfg, continuity_enabled=False)

    async def both():
        await asyncio.gather(
            call.run(make_spec(), turn, "a", []), call.run(make_spec(), turn, "b", [])
        )

    asyncio.run(both())
    assert events == ["send_start", "send_end", "mat_start", "mat_end"] * 2


def test_semaphore_wait_is_bounded_by_the_call_budget():
    cfg = replace(CFG, max_concurrent_calls=1, call_timeout_s=0.3, cancel_timeout_s=0.1)
    adapter = FakeAdapter(done(), delay=0.6)
    call = make_call(adapter, cfg=cfg)
    turn = make_turn(cfg, continuity_enabled=False)

    async def both():
        return await asyncio.gather(
            call.run(make_spec(), turn, "a", []), call.run(make_spec(), turn, "b", [])
        )

    first, second = asyncio.run(both())
    assert "hello" in first and C.A2A_TIMEOUT.value in second
    assert len(adapter.calls) == 1


# ---------------------------------------------------------------------- logging


def test_exactly_one_call_record_with_fields_and_no_content(caplog):
    adapter = FakeAdapter(
        done(
            files=(
                RemoteFilePart(
                    name="confidential-name.pdf",
                    raw=b"x",
                    url="https://u.example.com/p?k=1",
                ),
            )
        )
    )
    resolver = FakeResolver(
        files=[OutgoingFile("secret-upload.pdf", "application/pdf", b"12345")]
    )
    mat = FakeMaterializer(
        MaterializeReport(
            saved=[("confidential-name.pdf", "application/pdf", 7)],
            skipped=[("x", SkipReason.TOO_LARGE)],
        )
    )
    run(
        make_call(adapter, resolver=resolver, materializer=mat),
        message=SECRET_TEXT,
        files=["secret-upload.pdf"],
        turn=make_turn(working_dir="/w"),
    )
    records = call_records(caplog)
    assert len(records) == 1
    r = records[0]
    expected = {
        "app_id": 1,
        "agent_id": 7,
        "connection_id": 11,
        "conversation_id": 3,
        "state": "completed",
        "outcome": "ok",
        "files_sent": 1,
        "bytes_sent": 5,
        "files_received": 1,
        "files_skipped": 1,
        "bytes_received": 7,
        "hop": 1,
    }
    for key, value in expected.items():
        assert getattr(r, key) == value, key
    assert isinstance(r.latency_ms, float)
    text = caplog.text
    for forbidden in (
        SECRET_TEXT,
        "secret-upload",
        "confidential-name",
        "u.example.com",
        "https://",
    ):
        assert forbidden not in text
    assert not hasattr(r, "task_id") and not hasattr(r, "context_id")


@pytest.mark.parametrize(
    "setup",
    ["hop", "disabled", "file", "error"],
)
def test_refused_and_failed_calls_also_log_exactly_one_record(caplog, setup):
    cfg, turn, files, resolver = CFG, make_turn(), [], FakeResolver()
    outcome = done()
    if setup == "hop":
        turn = make_turn(hop=9)
    elif setup == "disabled":
        cfg = replace(CFG, enabled=False)
    elif setup == "file":
        files, resolver = ["a"], FakeResolver(reject=[("a", C.A2A_FILE_NOT_FOUND)])
    else:
        outcome = RemoteOutcome(state=RemoteState.ERROR, error_code=C.A2A_UNREACHABLE)
    run(
        make_call(FakeAdapter(outcome), resolver=resolver, cfg=cfg),
        turn=turn,
        files=files,
    )
    assert len(call_records(caplog)) == 1


# ------------------------------------------------------------------ turn context


class _Agent:
    app_id = 1
    agent_id = 7
    has_memory = True


def test_turn_build_reads_hop_continuity_and_pre_turn_output(tmp_path):
    (tmp_path / "output").mkdir()
    (tmp_path / "output" / "old.txt").write_text("x")
    turn = A2ATurnContext.build(
        _Agent(), {"a2a_hop": 3, "user_id": 1}, str(tmp_path), 5, CFG, session_id="s"
    )
    assert turn.hop == 3 and turn.continuity_enabled is True
    assert turn.pre_turn_output == frozenset({"old.txt"})
    assert (turn.root_agent_id, turn.conversation_id, turn.expected_session_id) == (
        7,
        5,
        "s",
    )
    assert "user_id" not in repr(turn)


def test_turn_build_without_memory_or_conversation_disables_continuity():
    class NoMem(_Agent):
        has_memory = False

    assert A2ATurnContext.build(NoMem(), None, None, 5, CFG).continuity_enabled is False
    assert (
        A2ATurnContext.build(_Agent(), None, None, None, CFG).continuity_enabled
        is False
    )


def test_turn_build_malformed_hop_is_refused_not_reset():
    turn = A2ATurnContext.build(_Agent(), {"a2a_hop": "evil"}, None, 5, CFG)
    adapter = FakeAdapter(done())
    out = run(make_call(adapter), turn=turn)
    assert C.A2A_HOP_LIMIT.value in out and adapter.calls == []


# ------------------------------------------------- review round 1: ordering, cancel, retry


def test_continuity_is_persisted_before_materialize():
    store = FakeStore()
    seen = {}
    mat = FakeMaterializer(on_call=lambda: seen.update(ops=list(store.ops)))
    adapter = FakeAdapter(
        done(
            state=RemoteState.INPUT_REQUIRED,
            task_id="t2",
            context_id="c2",
            files=(RemoteFilePart(name="r", raw=b"x"),),
        )
    )
    run(make_call(adapter, store, materializer=mat))
    assert ("save", 7, 3, 11, "c2", "t2", None) in seen["ops"]


def test_materialize_failure_still_returns_result_and_persists(caplog):
    store = FakeStore()
    mat = FakeMaterializer(raises=OSError("disk full: /secret/path"))
    adapter = FakeAdapter(
        done(files=(RemoteFilePart(name="r", raw=b"x"),), context_id="c3")
    )
    out = run(make_call(adapter, store, materializer=mat))
    assert "hello" in out and "not retrieved" in out and "secret/path" not in out
    assert store.state == ContinuityState("c3", None)
    (rec,) = call_records(caplog)
    assert rec.error_class == "OSError" and "secret/path" not in caplog.text


def test_response_bytes_are_dropped_before_the_permit_is_released():
    import gc
    import weakref

    cfg = replace(CFG, max_concurrent_calls=1)
    part = RemoteFilePart(name="r", raw=b"x" * 10)
    ref = weakref.ref(part)
    seen = {}

    class Adapter(FakeAdapter):
        async def send(self, spec, msg, *, deadline_s):
            if self.calls:  # second call: the first permit is already released
                gc.collect()
                seen["alive"] = ref() is not None
            return await super().send(spec, msg, deadline_s=deadline_s)

    adapter = Adapter(done(files=(part,)), done())
    del part

    class ForgetfulMaterializer(FakeMaterializer):
        async def materialize(self, parts, **kw):  # keeps no reference to the parts
            return self.report

    call = make_call(adapter, materializer=ForgetfulMaterializer(), cfg=cfg)
    turn = make_turn(cfg, continuity_enabled=False)

    async def two():
        await call.run(make_spec(), turn, "a", [])
        await call.run(make_spec(), turn, "b", [])

    asyncio.run(two())
    assert seen["alive"] is False


def test_outgoing_files_are_resolved_only_after_the_permit_is_held():
    events: list[str] = []
    cfg = replace(CFG, max_concurrent_calls=1)
    adapter = FakeAdapter(done(), delay=0.02, events=events)
    resolver = FakeResolver(
        files=[OutgoingFile("a", "text/plain", b"x")], events=events
    )
    call = make_call(adapter, resolver=resolver, cfg=cfg)
    turn = make_turn(cfg, continuity_enabled=False)

    async def both():
        await asyncio.gather(
            call.run(make_spec(), turn, "a", ["a"]),
            call.run(make_spec(), turn, "b", ["a"]),
        )

    asyncio.run(both())
    assert events == ["resolve", "send_start", "send_end"] * 2


def test_cancel_during_send_frees_permit_and_lock_and_logs_one_cancelled_record(caplog):
    from services.a2a_client.continuity import continuity_lock

    cfg = replace(CFG, max_concurrent_calls=1)
    adapter = FakeAdapter(done(), delays=[30.0])
    call = make_call(adapter, FakeStore(), cfg=cfg)
    turn = make_turn(cfg)
    spec = make_spec()

    async def scenario():
        first = asyncio.ensure_future(call.run(spec, turn, "a", []))
        await asyncio.sleep(0.05)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert not continuity_lock(3, 11).locked()
        return await asyncio.wait_for(call.run(spec, turn, "b", []), 2.0)

    assert "hello" in asyncio.run(scenario())
    assert [r.outcome for r in call_records(caplog)] == ["cancelled", "ok"]


def test_cancel_while_waiting_on_the_lock_does_not_disturb_the_holder(caplog):
    adapter = FakeAdapter(done(), delay=0.2)
    call = make_call(adapter, FakeStore())
    turn, spec = make_turn(), make_spec()

    async def scenario():
        holder = asyncio.ensure_future(call.run(spec, turn, "a", []))
        await asyncio.sleep(0.05)
        waiter = asyncio.ensure_future(call.run(spec, turn, "b", []))
        await asyncio.sleep(0.05)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        return await holder

    assert "hello" in asyncio.run(scenario())
    assert len(adapter.calls) == 1
    assert sorted(r.outcome for r in call_records(caplog)) == ["cancelled", "ok"]


def test_cancel_during_materialize_releases_the_permit_and_keeps_the_pending_id():
    cfg = replace(CFG, max_concurrent_calls=1)
    store = FakeStore()
    adapter = FakeAdapter(
        done(
            state=RemoteState.INPUT_REQUIRED,
            task_id="t8",
            context_id="c8",
            files=(RemoteFilePart(name="r", raw=b"x"),),
        ),
        done(),
    )
    mat = FakeMaterializer(delays=[30.0])
    call = make_call(adapter, store, materializer=mat, cfg=cfg)
    turn, spec = make_turn(cfg), make_spec()

    async def scenario():
        first = asyncio.ensure_future(call.run(spec, turn, "a", []))
        await asyncio.sleep(0.05)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        return await asyncio.wait_for(call.run(spec, turn, "b", []), 2.0)

    assert asyncio.run(scenario())
    assert ("save", 7, 3, 11, "c8", "t8", None) in store.ops


def test_second_same_key_caller_times_out_on_the_lock():
    cfg = replace(CFG, call_timeout_s=0.3, cancel_timeout_s=0.1)
    adapter = FakeAdapter(done(), delay=0.6)
    call = make_call(adapter, FakeStore(), cfg=cfg)
    turn, spec = make_turn(cfg), make_spec()

    async def both():
        return await asyncio.gather(
            call.run(spec, turn, "a", []), call.run(spec, turn, "b", [])
        )

    first, second = asyncio.run(both())
    assert "hello" in first and C.A2A_TIMEOUT.value in second
    assert len(adapter.calls) == 1


def test_timeout_mid_retry_reports_timeout_and_leaves_the_row_cleared():
    store = FakeStore(ContinuityState("stale", "stalet"))
    adapter = FakeAdapter(
        RemoteOutcome(state=RemoteState.ERROR, error_code=C.A2A_CONTEXT_REJECTED),
        RemoteOutcome(state=RemoteState.TIMEOUT, error_code=C.A2A_TIMEOUT),
    )
    out = run(make_call(adapter, store))
    assert C.A2A_TIMEOUT.value in out and len(adapter.calls) == 2
    assert store.state is None
    assert not [op for op in store.ops if op[0] == "save"]


def test_retry_is_skipped_when_too_little_time_is_left_but_the_row_is_still_cleared():
    cfg = replace(CFG, call_timeout_s=9.0, cancel_timeout_s=5.0)  # 1 + 5 + 4 = 10 > 9
    store = FakeStore(ContinuityState("stale", "stalet"))
    adapter = FakeAdapter(
        RemoteOutcome(state=RemoteState.ERROR, error_code=C.A2A_CONTEXT_REJECTED)
    )
    out = run(make_call(adapter, store, cfg=cfg), turn=make_turn(cfg))
    assert C.A2A_CONTEXT_REJECTED.value in out
    assert len(adapter.calls) == 1
    assert "clear" in [op[0] for op in store.ops] and store.state is None


def test_continuity_is_read_before_the_permit_is_taken():
    cfg = replace(CFG, max_concurrent_calls=1)
    events: list[str] = []

    class Store(FakeStore):
        async def get(self, *a):
            events.append("get")
            return await super().get(*a)

    adapter = FakeAdapter(done(), delay=0.02, events=events)
    call = make_call(adapter, Store(), cfg=cfg)
    turn = make_turn(cfg)

    async def both():
        await asyncio.gather(
            call.run(make_spec(connection_id=1), turn, "a", []),
            call.run(make_spec(connection_id=2), turn, "b", []),
        )

    asyncio.run(both())
    # Both reads happen before the first send finishes: the second call read its state while queued.
    assert events.index("get", events.index("get") + 1) < events.index("send_end")


def test_materialize_exception_does_not_claim_every_file_failed():
    mat = FakeMaterializer(raises=OSError("x"))
    adapter = FakeAdapter(done(files=(RemoteFilePart(name="r", raw=b"x"),)))
    out = run(make_call(adapter, materializer=mat))
    assert "may have been saved" in out


def test_record_shows_the_remote_state_even_when_cancelled_after_the_answer(caplog):
    mat = FakeMaterializer(delays=[30.0])
    adapter = FakeAdapter(done(files=(RemoteFilePart(name="r", raw=b"x"),)))
    call = make_call(adapter, materializer=mat)

    async def scenario():
        t = asyncio.ensure_future(call.run(make_spec(), make_turn(), "a", []))
        await asyncio.sleep(0.05)
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t

    asyncio.run(scenario())
    (rec,) = call_records(caplog)
    assert rec.outcome == "cancelled" and rec.state == "completed"


def test_input_required_without_context_id_logs_no_context(caplog):
    store = FakeStore()
    adapter = FakeAdapter(
        done(state=RemoteState.INPUT_REQUIRED, task_id="t1", context_id="")
    )
    run(make_call(adapter, store))
    assert not [op for op in store.ops if op[0] == "save"]
    assert any("outcome=no_context" in r.getMessage() for r in caplog.records)


def test_turn_context_requires_a_receive_budget():
    with pytest.raises(TypeError):
        A2ATurnContext(
            app_id=1, root_agent_id=1, conversation_id=1, continuity_enabled=False
        )


def test_read_hop_value_matches_read_hop():
    from utils.a2a_hops import (
        A2A_HOP_MALFORMED,
        A2A_HOP_METADATA_KEY,
        read_hop,
        read_hop_value,
    )

    for value in (0, 3, 3.0, 3.5, True, "2", None, -1, float("nan"), 10**6):
        assert read_hop_value(value) == read_hop({A2A_HOP_METADATA_KEY: value})
    assert read_hop_value("x") == A2A_HOP_MALFORMED


# ------------------------------------------------------------- turn deadline


def test_turn_build_sets_a_deadline_inside_the_agent_run_timeout():
    import time

    from tools.stream_guard import AGENT_RUN_TIMEOUT_SECONDS

    before = time.monotonic()
    turn = A2ATurnContext.build(_Agent(), None, None, 5, CFG)
    left = turn.turn_deadline - before
    assert left <= AGENT_RUN_TIMEOUT_SECONDS - rc.TURN_DEADLINE_MARGIN_S + 1.0
    assert left > 0


def test_abuild_lists_the_output_dir_off_the_loop(tmp_path):
    (tmp_path / "output").mkdir()
    (tmp_path / "output" / "a.txt").write_text("x")
    turn = asyncio.run(A2ATurnContext.abuild(_Agent(), None, str(tmp_path), 5, CFG))
    assert turn.pre_turn_output == frozenset({"a.txt"})


def test_call_budget_is_capped_by_the_turn_deadline():
    import time

    adapter = FakeAdapter(done())
    cfg = replace(CFG, call_timeout_s=120.0, cancel_timeout_s=1.0)
    turn = make_turn(cfg, turn_deadline=time.monotonic() + 20.0)
    run(make_call(adapter, cfg=cfg), turn=turn)
    # remaining ~20 s minus cancel + cleanup reserve, never the 120 s call timeout
    assert adapter.calls[0][2] <= 20.0 - cfg.cancel_timeout_s - rc.CLEANUP_MARGIN_S


def test_call_after_the_turn_deadline_is_refused_without_network():
    import time

    adapter = FakeAdapter(done())
    turn = make_turn(turn_deadline=time.monotonic() - 1.0)
    out = run(make_call(adapter), turn=turn)
    assert adapter.calls == [] and "A2A_TIMEOUT" in out


def test_config_logs_one_warning_when_call_timeout_reaches_the_run_timeout(caplog):
    from tools.stream_guard import AGENT_RUN_TIMEOUT_SECONDS
    from utils import a2a_client_config as cc

    caplog.set_level("WARNING", logger=cc.logger.name)
    cc.logger.addHandler(caplog.handler)
    try:
        cc._warn_if_call_exceeds_run_timeout(
            replace(CFG, call_timeout_s=AGENT_RUN_TIMEOUT_SECONDS + 1.0), AGENT_RUN_TIMEOUT_SECONDS
        )
        cc._warn_if_call_exceeds_run_timeout(replace(CFG, call_timeout_s=10.0), AGENT_RUN_TIMEOUT_SECONDS)
    finally:
        cc.logger.removeHandler(caplog.handler)
    assert sum("A2A_CLIENT_CALL_TIMEOUT_S" in r.getMessage() for r in caplog.records) == 1
