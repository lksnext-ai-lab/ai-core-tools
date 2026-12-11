"""The error conversions around DBOS step exhaustion and the helpers of ``scheduling.input_channel_turns`` (AD-7/AD-9).

DBOS is not involved: the step functions the wrappers call are replaced by doubles that raise the real
``DBOSMaxStepRetriesExceeded``. The invariants: an exhausted step never leaks the message of the original error (only
fixed-message types or a plain ``TurnStorageError`` leave), and a retryable reply failure ends as a ``failed`` part
result with a stable code.
"""

from __future__ import annotations

import types

import pytest
from dbos import error as dbos_error
from scheduling import input_channel_turns as ict
from services.input_channels import error_codes
from services.input_channels.reply_sender import RetryableReplyError
from services.input_channels.runtime_errors import (
    RuntimeBusyError,
    TurnStepError,
    TurnStorageError,
)
from services.input_channels.step_results import PartResult, ReplyOutcome

SECRET = "message text that must never leave a step"


def exhausted(*errors: Exception) -> dbos_error.DBOSMaxStepRetriesExceeded:
    return dbos_error.DBOSMaxStepRetriesExceeded("step", 3, list(errors))


def raising(exc: Exception):
    async def step(*_args, **_kwargs):
        raise exc

    return step


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("code", "expected"),
    [
        (error_codes.PROVIDER_THROTTLED, error_codes.PROVIDER_THROTTLED),
        (error_codes.PROVIDER_UNAVAILABLE, error_codes.PROVIDER_UNAVAILABLE),
        ("SOMETHING_ELSE", error_codes.PROVIDER_UNAVAILABLE),
    ],
)
async def test_an_exhausted_send_step_with_a_retryable_error_is_a_failed_part(monkeypatch, code, expected):
    monkeypatch.setattr(ict, "ic_send_reply_part_step", raising(exhausted(RetryableReplyError(code))))
    assert await ict._send_part(1, 0) == PartResult(ReplyOutcome.FAILED, expected)


@pytest.mark.asyncio
@pytest.mark.parametrize("errors", [[], [ValueError(SECRET)]])
async def test_an_exhausted_send_step_without_a_retryable_error_is_a_plain_storage_error(monkeypatch, errors):
    monkeypatch.setattr(ict, "ic_send_reply_part_step", raising(exhausted(*errors)))
    with pytest.raises(TurnStorageError) as caught:
        await ict._send_part(1, 0)
    assert SECRET not in repr(caught.value) and caught.value.__cause__ is None
    assert caught.value.__suppress_context__ is True  # ``from None``: the original is neither chained nor kept


@pytest.mark.asyncio
async def test_an_exhausted_begin_step_raises_the_last_typed_error_or_a_plain_storage_error(monkeypatch):
    monkeypatch.setattr(ict, "ic_begin_event_step", raising(exhausted(RuntimeBusyError())))
    with pytest.raises(RuntimeBusyError):
        await ict._begin_step(1)
    for errors in ([], [ValueError(SECRET)]):
        monkeypatch.setattr(ict, "ic_begin_event_step", raising(exhausted(*errors)))
        with pytest.raises(TurnStorageError) as caught:
            await ict._begin_step(1)
        assert SECRET not in repr(caught.value) and caught.value.__context__ is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("errors", "expected"),
    [
        ([TurnStorageError(), RuntimeBusyError()], RuntimeBusyError),  # the LAST typed error wins
        ([RuntimeBusyError(), TurnStorageError()], TurnStorageError),
        ([RuntimeBusyError(), ValueError(SECRET)], TurnStorageError),  # an untyped last error hides the earlier one
        ([ValueError(SECRET), RuntimeBusyError()], RuntimeBusyError),
    ],
)
async def test_the_last_error_of_an_exhausted_begin_or_finish_step_decides_the_type(monkeypatch, errors, expected):
    monkeypatch.setattr(ict, "ic_begin_event_step", raising(exhausted(*errors)))
    monkeypatch.setattr(ict, "ic_finish_event_step", raising(exhausted(*errors)))
    with pytest.raises(Exception) as begin:
        await ict._begin_step(1)
    with pytest.raises(Exception) as finish:
        await ict._finish_step(1, "replied", None)
    for caught in (begin, finish):
        assert type(caught.value) is expected
        assert SECRET not in repr(caught.value) and caught.value.__context__ is None


@pytest.mark.asyncio
async def test_a_finish_step_returns_normally_and_an_exhausted_one_raises_a_typed_error(monkeypatch):
    async def done(*_args):
        return None

    monkeypatch.setattr(ict, "ic_finish_event_step", done)
    assert await ict._finish_step(1, "replied", None) is None
    monkeypatch.setattr(ict, "ic_finish_event_step", raising(exhausted(RuntimeBusyError())))
    with pytest.raises(RuntimeBusyError):
        await ict._finish_step(1, "replied", None)
    monkeypatch.setattr(ict, "ic_finish_event_step", raising(exhausted(ValueError(SECRET))))
    with pytest.raises(TurnStorageError) as caught:
        await ict._finish_step(1, "replied", None)
    assert SECRET not in repr(caught.value)


@pytest.mark.parametrize(
    ("step_status", "expected"),
    [
        (None, False),
        (types.SimpleNamespace(current_attempt=None, max_attempts=5), False),
        (types.SimpleNamespace(current_attempt=2, max_attempts=None), False),
        (types.SimpleNamespace(current_attempt=3, max_attempts=5), False),
        (types.SimpleNamespace(current_attempt=4, max_attempts=5), True),
        (types.SimpleNamespace(current_attempt=5, max_attempts=5), True),  # past the last: still "last"
    ],
)
def test_the_last_attempt_is_known_only_when_dbos_says_so(monkeypatch, step_status, expected):
    monkeypatch.setattr(ict, "DBOS", types.SimpleNamespace(step_status=step_status))
    assert ict._is_last_attempt() is expected


def test_a_workflow_without_an_id_is_a_fixed_error_never_a_default(monkeypatch):
    monkeypatch.setattr(ict, "DBOS", types.SimpleNamespace(workflow_id=None))
    with pytest.raises(TurnStepError):
        ict._current_workflow_id()
    monkeypatch.setattr(ict, "DBOS", types.SimpleNamespace(workflow_id="input-channel-event-1-x"))
    assert ict._current_workflow_id() == "input-channel-event-1-x"


def test_without_dbos_the_enqueue_and_the_maintenance_operations_refuse_with_a_fixed_message(monkeypatch):
    monkeypatch.setattr(ict, "DBOS", None)
    with pytest.raises(RuntimeError, match="not available"):
        ict.enqueue_event(event_id=1, channel_id=1, event_key_hash="h", partition_key="p", notice=False)
    with pytest.raises(RuntimeError, match="not available"):
        ict.default_workflow_ops()


# ------------------------------------------------------------------ the module without DBOS installed


@pytest.fixture
def module_without_dbos(monkeypatch):
    """A private copy of the module imported while ``dbos`` is not importable (the tooling / pre-install case).

    The copy has its own name, so the real module (and DBOS's registry of its workflows) is untouched.
    """
    import importlib.util
    import sys

    monkeypatch.setitem(sys.modules, "dbos", None)
    spec = importlib.util.spec_from_file_location("ict_without_dbos", ict.__file__)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.asyncio
async def test_without_dbos_installed_every_entry_point_refuses_with_a_fixed_message(module_without_dbos):
    m = module_without_dbos
    assert m.DBOS is None and m.SetWorkflowID is None and m.DBOSMaxStepRetriesExceeded is None
    for call in (
        lambda: m.ic_begin_event_step(1),
        lambda: m.ic_run_agent_step(1),
        lambda: m.ic_send_reply_part_step(1, 0),
        lambda: m.ic_finish_event_step(1, "replied", None),
        lambda: m.input_channel_turn_workflow(1),
        lambda: m.input_channel_notice_workflow(1),
        lambda: m.input_channel_maintenance(None),
    ):
        with pytest.raises(RuntimeError, match="DBOS is not installed"):
            await call()
    with pytest.raises(RuntimeError, match="not available"):
        m.enqueue_event(event_id=1, channel_id=1, event_key_hash="h", partition_key="p", notice=True)
