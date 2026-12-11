"""Every exception a step can raise survives pickling (DBOS stores and replays step exceptions) (step_018)."""

import importlib
import pickle

import pytest
from services.input_channels import reply_sender, runtime_errors
from services.input_channels.event_states import InvalidTransitionError

# Import every module that defines a FixedMessageError subclass before sweeping.
for _module in (
    "services.input_channels.conversation_guard",
    "services.input_channels.turn_context",
    "services.input_channels.workflow_port",
    "services.input_channels.reply_sender",
):
    importlib.import_module(_module)


def _all_subclasses(base):
    for sub in base.__subclasses__():
        yield sub
        yield from _all_subclasses(sub)


SWEEP = sorted(
    set(_all_subclasses(runtime_errors.FixedMessageError)), key=lambda c: c.__qualname__
)
STATEFUL = [
    runtime_errors.TurnStorageError(True),
    reply_sender.RetryableReplyError("PROVIDER_THROTTLED", 3.0),
    reply_sender.RetryableReplyError("PROVIDER_UNAVAILABLE"),
    InvalidTransitionError(),
]


def _same(a, b):
    return (
        type(a) is type(b)
        and str(a) == str(b)
        and getattr(a, "transient", None) == getattr(b, "transient", None)
        and getattr(a, "error_code", None) == getattr(b, "error_code", None)
        and getattr(a, "retry_after", None) == getattr(b, "retry_after", None)
    )


def test_the_sweep_finds_the_known_classes():
    names = {c.__name__ for c in SWEEP}
    assert {
        "RuntimeBusyError",
        "GuardUnavailableError",
        "ConversationBindCancelled",
        "ConversationBindFailed",
        "TurnStorageError",
        "ConversationBusyTimeout",
        "ChannelConfigUnreadable",
        "ProcessingUnavailableError",
    } <= names


@pytest.mark.parametrize(
    "cls",
    [c for c in SWEEP if c is not reply_sender.RetryableReplyError],
    ids=lambda c: c.__name__,
)
def test_every_fixed_message_error_round_trips(cls):
    exc = cls()
    assert _same(exc, pickle.loads(pickle.dumps(exc)))


@pytest.mark.parametrize(
    "exc",
    STATEFUL,
    ids=lambda e: (
        f"{type(e).__name__}-{getattr(e, 'error_code', getattr(e, 'transient', ''))}"
    ),
)
def test_stateful_exceptions_keep_their_fields(exc):
    assert _same(exc, pickle.loads(pickle.dumps(exc)))


def test_round_trip_inside_dbos_retry_exhaustion():
    exceptions = pytest.importorskip("dbos._error")
    cases = [
        cls() for cls in SWEEP if cls is not reply_sender.RetryableReplyError
    ] + STATEFUL
    error = exceptions.DBOSMaxStepRetriesExceeded("step", 3, cases)
    from dbos._serialization import (
        DefaultSerializer,
        deserialize_exception,
        serialize_exception,
    )

    serializer = DefaultSerializer()
    serialized, name = serialize_exception(error, None, serializer)
    restored = deserialize_exception(serialized, name, serializer)
    assert type(restored) is type(error)
    assert [type(e) for e in restored.errors] == [type(e) for e in cases]
