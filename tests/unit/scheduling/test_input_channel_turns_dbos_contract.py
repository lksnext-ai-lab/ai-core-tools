"""DBOS-visible names of the input channel workers must not change (AD-7).

DBOS persists queue names, schedule names, workflow ids and function qualified names; renaming or moving any of them
breaks the recovery of in-flight events after a deploy. These tests pin them, the retry policy of the steps (read
from the REAL decorated steps) and the enqueue / registration calls (with a double of DBOS).
"""

import contextlib
import inspect
import types
from typing import ClassVar

import pytest
from scheduling import input_channel_turns as ict
from services.input_channels import reply_sender, turn_budget, turn_flow
from utils.input_channels_config import get_input_channels_config

STEPS = {
    "ic_begin_event_step": ["event_id"],
    "ic_run_agent_step": ["event_id"],
    "ic_send_reply_part_step": ["event_id", "part_index"],
    "ic_finish_event_step": ["event_id", "status", "error_code"],
}
WORKFLOWS = {
    "input_channel_turn_workflow": ["event_id"],
    "input_channel_notice_workflow": ["event_id"],
    "input_channel_maintenance": ["scheduled_time", "context"],
}
HASH = "ab" * 32


def test_queue_schedule_and_prefix_names_are_stable():
    assert ict.TURN_QUEUE == "input-channel-turns"
    assert ict.NOTICE_QUEUE == "input-channel-notices"
    assert ict.MAINTENANCE_QUEUE == "input-channel-maintenance"
    assert ict.MAINTENANCE_SCHEDULE == "input-channel-maintenance"
    assert ict.WORKFLOW_ID_PREFIX == "input-channel-event"


def test_the_retention_ids_and_queues_are_stable():
    # Phase (f) deletes only what matches these: renaming one leaves rows behind (or deletes the wrong ones).
    assert ict.RETENTION_ID_PREFIXES == ["input-channel-event-", "sched-input-channel-maintenance-"]
    assert ict.RETENTION_QUEUES == ["input-channel-turns", "input-channel-notices", "input-channel-maintenance"]


def test_workflow_id_format_is_stable():
    assert ict.workflow_id_for(7, HASH) == "input-channel-event-7-" + HASH


@pytest.mark.parametrize("name", [*STEPS, *WORKFLOWS])
def test_dbos_function_identity_is_stable(name):
    function = getattr(ict, name)
    for candidate in (function, inspect.unwrap(function)):
        assert candidate.__name__ == name
        assert candidate.__qualname__ == name
        assert candidate.__module__ == "scheduling.input_channel_turns"
    assert inspect.iscoroutinefunction(inspect.unwrap(function))


@pytest.mark.parametrize("name, params", [*STEPS.items(), *WORKFLOWS.items()])
def test_dbos_function_signatures_are_stable(name, params):
    assert (
        list(inspect.signature(inspect.unwrap(getattr(ict, name))).parameters) == params
    )


@pytest.mark.parametrize(
    "name, attempts",
    [
        ("input_channel_turn_workflow", 3),
        ("input_channel_notice_workflow", 3),
        ("input_channel_maintenance", 1),
    ],
)
def test_recovery_attempts_of_the_workflows(name, attempts, decorator_options):
    assert decorator_options.workflows[name]["max_recovery_attempts"] == attempts


# ------------------------------------------------------------------ the retry policy of the real steps


class _RecordingDbos:
    """Stand-in for ``dbos.DBOS`` that records the options each decorator received."""

    steps: ClassVar[dict] = {}
    workflows: ClassVar[dict] = {}

    @classmethod
    def step(cls, **options):
        def decorate(fn):
            cls.steps[fn.__name__] = options
            return fn

        return decorate

    @classmethod
    def workflow(cls, **options):
        def decorate(fn):
            cls.workflows[fn.__name__] = options
            return fn

        return decorate


@pytest.fixture(scope="module")
def decorator_options():
    """Import a private copy of the module against a recording fake of ``dbos``: what the REAL decorators were
    given (``steps``) and (``workflows``), without introspecting DBOS internals."""
    import importlib.util
    import sys

    _RecordingDbos.steps, _RecordingDbos.workflows = {}, {}
    fake = types.ModuleType("dbos")
    fake.DBOS = _RecordingDbos
    fake.SetEnqueueOptions = fake.SetWorkflowID = fake.SetWorkflowTimeout = (
        contextlib.nullcontext
    )
    fake.error = types.SimpleNamespace(
        DBOSMaxStepRetriesExceeded=type("X", (Exception,), {})
    )
    saved = sys.modules.get("dbos")
    sys.modules["dbos"] = fake
    try:
        spec = importlib.util.spec_from_file_location(
            "ict_recording_copy", ict.__file__
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        if saved is not None:
            sys.modules["dbos"] = saved
        else:
            sys.modules.pop("dbos", None)
    return types.SimpleNamespace(
        steps=dict(_RecordingDbos.steps), workflows=dict(_RecordingDbos.workflows)
    )


def test_every_step_and_workflow_is_registered_with_its_options(decorator_options):
    assert set(decorator_options.steps) == set(STEPS)
    assert set(decorator_options.workflows) == set(WORKFLOWS)
    for name, options in decorator_options.steps.items():
        assert {"retries_allowed"} <= set(options), name


def test_the_send_step_retries_with_the_turn_budget_policy_and_the_configured_attempts(
    decorator_options,
):
    options = decorator_options.steps["ic_send_reply_part_step"]
    assert options["retries_allowed"] is True
    assert options["interval_seconds"] == turn_budget.STEP_RETRY_INTERVAL_SECONDS
    assert options["backoff_rate"] == turn_budget.STEP_RETRY_BACKOFF_RATE
    assert options["max_attempts"] == get_input_channels_config().reply_max_attempts
    assert options["should_retry"] is turn_flow.retry_send


def test_the_agent_step_is_never_retried(decorator_options):
    assert decorator_options.steps["ic_run_agent_step"]["retries_allowed"] is False


@pytest.mark.parametrize("step", ["ic_begin_event_step", "ic_finish_event_step"])
def test_begin_and_finish_retry_only_transient_storage_trouble(step, decorator_options):
    options = decorator_options.steps[step]
    assert (
        options["retries_allowed"] is True
        and options["should_retry"] is turn_flow.retry_storage
    )
    assert options["interval_seconds"] == turn_budget.STEP_RETRY_INTERVAL_SECONDS
    assert options["max_attempts"] == ict.STORAGE_STEP_MAX_ATTEMPTS


def test_the_exhausted_send_policy_matches_what_the_holder_budget_assumes(
    decorator_options,
):
    cfg = get_input_channels_config()
    delays = sum(
        turn_budget.STEP_RETRY_INTERVAL_SECONDS * turn_budget.STEP_RETRY_BACKOFF_RATE**k
        for k in range(
            decorator_options.steps["ic_send_reply_part_step"]["max_attempts"] - 1
        )
    )
    per_attempt = (
        turn_budget.PROVIDER_SEND_BUDGET_SECONDS + cfg.reply_max_retry_delay_seconds
    )
    assert turn_budget.sends_budget(cfg) == cfg.max_reply_messages * (
        cfg.reply_max_attempts * per_attempt + delays
    )
    assert ict.workflow_timeout_seconds() >= 2 * turn_budget.turn_holder_budget(cfg)


def test_the_retry_predicates_accept_only_what_is_safe_to_repeat():
    from services.input_channels.runtime_errors import (
        GuardUnavailableError,
        RuntimeBusyError,
        TurnStorageError,
    )

    retry = reply_sender.RetryableReplyError("PROVIDER_UNAVAILABLE")
    assert turn_flow.retry_send(retry) and not turn_flow.retry_storage(retry)
    for safe in (RuntimeBusyError(), TurnStorageError(transient=True)):
        assert turn_flow.retry_send(safe) and turn_flow.retry_storage(safe)
    for unsafe in (
        TurnStorageError(transient=False),
        GuardUnavailableError(),
        ValueError("x"),
    ):
        assert not turn_flow.retry_send(unsafe) and not turn_flow.retry_storage(unsafe)


# ------------------------------------------------------------------ enqueue and registration with a double


class FakeDbos:
    def __init__(self):
        self.enqueued = []
        self.queues = []
        self.schedules = []
        self.resumed = []

    def enqueue_workflow(self, queue, workflow, *args):
        self.enqueued.append((queue, workflow, args))

    async def register_queue_async(self, name, **options):
        self.queues.append((name, options))

    async def apply_schedules_async(self, schedules):
        self.schedules.extend(schedules)

    def resume_schedule(self, name):
        self.resumed.append(name)


@pytest.fixture
def fake_dbos(monkeypatch):
    fake = FakeDbos()
    events = {"ids": [], "options": [], "timeouts": []}

    @contextlib.contextmanager
    def set_workflow_id(workflow_id):
        events["ids"].append(workflow_id)
        yield

    @contextlib.contextmanager
    def set_enqueue_options(**options):
        events["options"].append(options)
        yield

    @contextlib.contextmanager
    def set_workflow_timeout(seconds):
        events["timeouts"].append(seconds)
        yield

    monkeypatch.setattr(ict, "DBOS", fake)
    monkeypatch.setattr(ict, "SetWorkflowID", set_workflow_id)
    monkeypatch.setattr(ict, "SetEnqueueOptions", set_enqueue_options)
    monkeypatch.setattr(ict, "SetWorkflowTimeout", set_workflow_timeout)
    return fake, events


def test_a_turn_is_enqueued_with_the_deterministic_id_the_partition_key_and_only_the_event_id(
    fake_dbos,
):
    fake, events = fake_dbos
    workflow_id = ict.enqueue_event(
        event_id=5,
        channel_id=7,
        event_key_hash=HASH,
        partition_key="cd" * 32,
        notice=False,
    )
    assert workflow_id == "input-channel-event-7-" + HASH
    assert events["ids"] == [workflow_id]
    assert events["options"] == [{"queue_partition_key": "cd" * 32}]
    assert events["timeouts"] == [ict.workflow_timeout_seconds()]
    assert fake.enqueued == [(ict.TURN_QUEUE, ict.input_channel_turn_workflow, (5,))]


def test_a_notice_goes_to_its_own_queue_without_a_partition(fake_dbos):
    fake, events = fake_dbos
    ict.enqueue_event(
        event_id=5, channel_id=7, event_key_hash=HASH, partition_key=None, notice=True
    )
    assert events["options"] == []
    assert fake.enqueued == [
        (ict.NOTICE_QUEUE, ict.input_channel_notice_workflow, (5,))
    ]


def test_a_turn_without_partition_key_is_refused_with_a_fixed_message(fake_dbos):
    with pytest.raises(RuntimeError, match="needs a partition key"):
        ict.enqueue_event(
            event_id=5,
            channel_id=7,
            event_key_hash=HASH,
            partition_key=None,
            notice=False,
        )
    assert fake_dbos[0].enqueued == []


def test_enqueue_without_dbos_fails_with_a_fixed_message(monkeypatch):
    monkeypatch.setattr(ict, "DBOS", None)
    with pytest.raises(RuntimeError, match="not available"):
        ict.enqueue_event(
            event_id=1,
            channel_id=2,
            event_key_hash=HASH,
            partition_key="x",
            notice=False,
        )


async def test_the_queues_are_registered_with_the_agreed_limits_and_the_schedule_is_applied(
    fake_dbos,
):
    fake, _ = fake_dbos
    await ict.register_input_channel_queues()
    workers = get_input_channels_config().max_concurrent_turns
    assert fake.queues == [
        (
            "input-channel-turns",
            {
                "partition_concurrency": 1,
                "worker_concurrency": workers,
                "polling_interval_sec": 0.5,
            },
        ),
        (
            "input-channel-notices",
            {"worker_concurrency": workers, "polling_interval_sec": 2.0},
        ),
        (
            "input-channel-maintenance",
            {"worker_concurrency": 1, "polling_interval_sec": 5.0},
        ),
    ]
    (schedule,) = fake.schedules
    assert schedule == {
        "schedule_name": "input-channel-maintenance",
        "workflow_fn": ict.input_channel_maintenance,
        "schedule": "* * * * *",
        "cron_timezone": "UTC",
        "context": None,
        "queue_name": "input-channel-maintenance",
    }
    assert fake.resumed == ["input-channel-maintenance"]
