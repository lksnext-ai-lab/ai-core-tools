"""Fetching one sandbox file in the middle of a turn, and the delivery of outputs at an approval pause."""

import asyncio
import os
import shutil
import subprocess
import tempfile
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import anyio
import pytest

import config as settings
import services.agent_execution_service as execution
import services.sandbox_output_pull as pull
from services.agent_execution_context import AgentExecutionContext
from services.agent_execution_service import (
    AgentExecutionService, PauseDelivery, _LazySandboxHandle, _LazySandboxProvider,
)
from services.file_management_service import FileManagementService
from services.sandbox_output_pull import FetchBudget, FetchStatus, PullLimits
from services.sandbox_session_service import sandbox_session_service
from tools.sandbox import chat_guard
from tools.sandbox.provider import SandboxExpiredError, SandboxHandle, SandboxProvider
from utils.config import get_app_config


class Remote(SandboxProvider):
    SUPPORTED_LANGUAGES = ["bash"]
    PROVIDER_NAME = "fake"

    def __init__(self, files=None, sizes=None, remote=True):
        self.files = dict(files or {})
        self.sizes = sizes
        self.requires_file_sync = remote
        self.created = 0
        self.gate: threading.Event | None = None
        self.workspace = tempfile.mkdtemp(dir=get_app_config()["TMP_BASE_FOLDER"])  # what the shell sees

    def create_sandbox(self, working_dir, **kwargs):
        self.created += 1
        return SandboxHandle("s1", working_dir, "fake")

    def destroy_sandbox(self, handle): ...
    def run_code(self, handle, code, **kwargs):
        """Really run the shell command on a mirror of ``files``."""
        for path, data in self.files.items():
            target = os.path.join(self.workspace, path)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, "wb") as fh:
                fh.write(data)
        done = subprocess.run(["bash", "-c", code], cwd=self.workspace, capture_output=True, text=True, timeout=10)
        return done.stdout + done.stderr
    def write_file(self, handle, filename, data): ...
    def touch_sandbox(self, handle, idle_timeout_s): ...

    def read_file(self, handle, filename):
        raise AssertionError("unbounded read")

    def read_file_limited(self, handle, filename, max_bytes):
        if self.gate is not None:
            self.gate.wait(10)
        return self.files[filename][: max_bytes + 1]

    def list_files(self, handle):
        return [f"/workspace/{p}" for p in self.files]

    def file_sizes(self, handle, rel_paths):
        if self.sizes is not None:
            return self.sizes
        return {p: len(self.files[p]) for p in rel_paths}


@pytest.fixture(autouse=True)
def no_persisted_sandbox_state():
    with patch("services.sandbox_session_service._persist_sandbox_state"), \
            patch("services.sandbox_session_service._clear_persisted_sandbox_state"):
        yield
    for key in list(sandbox_session_service._sessions):
        if key.startswith("conv_987654_"):
            sandbox_session_service.evict(key)


def make_ctx(provider, *, materialize=True) -> AgentExecutionContext:
    conv_id = uuid.uuid4().int % 10**12
    working_dir = os.path.join(get_app_config()["TMP_BASE_FOLDER"], "conversations", str(conv_id))
    execution._ensure_local_workspace_layout(working_dir)
    handle = _LazySandboxHandle(
        session_key=f"conv_987654_{conv_id}", provider=provider, working_dir=working_dir,
    )
    if materialize:
        handle.get()
    return AgentExecutionContext(
        agent_id=987654, agent=None, fresh_agent=None, enhanced_message="", image_files=[],
        effective_conv_id=conv_id, working_dir=working_dir, sandbox_handle=handle,
        sandbox_provider=_LazySandboxProvider(provider, handle), sandbox_session_key=handle.session_key,
        user_context={"user_id": 1, "app_id": 1},
    )


def staging(tmp_path) -> str:
    path = tmp_path / "staging"
    path.mkdir(exist_ok=True)
    return str(path)


async def registered(ctx) -> list[str]:
    files = await FileManagementService().list_attached_files(
        ctx.agent_id, ctx.user_context, str(ctx.effective_conv_id)
    )
    return sorted(f["filename"] for f in files)


def limits_setting(**values):
    return patch.multiple(settings, create=True, **{f"SANDBOX_PULL_{k}": v for k, v in values.items()})


async def test_a_fetched_file_is_still_delivered_exactly_once(tmp_path):
    ctx = make_ctx(Remote())
    ctx.sandbox_handle._provider.files["output/report.xlsx"] = b"cells"  # written during the turn

    result = await ctx.sandbox_handle.fetch_output_file("report.xlsx", staging(tmp_path))

    assert result.status is FetchStatus.FETCHED and result.size == 5
    assert result.path == os.path.join(os.path.realpath(staging(tmp_path)), "report.xlsx")
    with open(result.path, "rb") as fh:
        assert fh.read() == b"cells"
    assert os.listdir(os.path.join(ctx.working_dir, "output")) == [] and not ctx.outputs_pulled
    delivered = await AgentExecutionService()._register_new_outputs(ctx)
    assert [f.filename for f in delivered] == ["report.xlsx"] and await registered(ctx) == ["report.xlsx"]


async def test_output_prefix_subfolders_and_ambiguous_names(tmp_path):
    ctx = make_ctx(Remote({"output/a/x.txt": b"1", "output/b/x.txt": b"2", "output/a/only.txt": b"3",
                           "output/y.txt": b"top", "output/a/y.txt": b"sub"}))
    fetch = ctx.sandbox_handle.fetch_output_file

    assert (await fetch("output/only.txt", staging(tmp_path))).status is FetchStatus.FETCHED
    assert (await fetch("x.txt", staging(tmp_path))).status is FetchStatus.FAILED
    top = await fetch("y.txt", staging(tmp_path))
    with open(top.path, "rb") as fh:
        assert fh.read() == b"top"


OTHER_FILES = {"output/x": b"x", "output/a/b.txt": b"b", "input/y": b"y", "output/.hidden": b"h"}


async def test_a_missing_file_is_not_found_only_with_the_sandbox_proof(tmp_path):
    ctx = make_ctx(Remote(OTHER_FILES))

    result = await ctx.sandbox_handle.fetch_output_file("nope.txt", staging(tmp_path))

    assert result.status is FetchStatus.NOT_FOUND and result.path is None and os.listdir(staging(tmp_path)) == []


@pytest.mark.parametrize("name", ["../x", "a/b.txt", "/etc/passwd", ".hidden", "", "input/y"])
async def test_unusable_names_fail_and_write_nothing(tmp_path, name):
    ctx = make_ctx(Remote(OTHER_FILES))

    result = await ctx.sandbox_handle.fetch_output_file(name, staging(tmp_path))

    assert result.status is FetchStatus.FAILED and result.path is None and os.listdir(staging(tmp_path)) == []


HOSTILE_NAMES = ["a'b.txt", "$(touch pwned).txt", "`touch pwned`", "a;touch pwned", "*.txt", "[ab].txt", "-delete",
                 "two words.txt"]


@pytest.mark.parametrize("name", HOSTILE_NAMES)
async def test_a_listing_that_fails_never_reports_an_existing_file_as_missing(tmp_path, name):
    provider = Remote({f"output/sub/{name}": b"v2", "output/aa.txt": b"other"})
    provider.list_files = lambda handle: []  # what opensandbox, e2b and daytona answer when listing fails
    ctx = make_ctx(provider)

    result = await ctx.sandbox_handle.fetch_output_file(name, staging(tmp_path))

    assert result.status is FetchStatus.FAILED and not os.path.exists(os.path.join(provider.workspace, "pwned"))


@pytest.mark.parametrize("name", HOSTILE_NAMES)
async def test_the_absence_proof_matches_the_name_literally(tmp_path, name):
    provider = Remote({"output/aa.txt": b"other", "output/a.txt": b"other"})
    provider.list_files = lambda handle: []
    ctx = make_ctx(provider)

    result = await ctx.sandbox_handle.fetch_output_file(name, staging(tmp_path))

    assert result.status is FetchStatus.NOT_FOUND and not os.path.exists(os.path.join(provider.workspace, "pwned"))
    assert sorted(os.listdir(os.path.join(provider.workspace, "output"))) == ["a.txt", "aa.txt"]


@pytest.mark.parametrize("failure", ["no-output-dir", "shell-error", "no-bash", "echoed-command"])
async def test_without_a_positive_answer_a_missing_file_is_failed(tmp_path, failure):
    provider = Remote({} if failure == "no-output-dir" else {"output/x": b"x"})
    if failure == "shell-error":
        provider.run_code = MagicMock(side_effect=RuntimeError("boom"))
    elif failure == "no-bash":
        provider.SUPPORTED_LANGUAGES = ["python"]
    elif failure == "echoed-command":
        provider.run_code = lambda handle, code, **kwargs: f"error near: {code}"
    ctx = make_ctx(provider)
    if failure == "no-output-dir":
        shutil.rmtree(os.path.join(provider.workspace, "output"), ignore_errors=True)

    result = await ctx.sandbox_handle.fetch_output_file("nope", staging(tmp_path))

    assert result.status is FetchStatus.FAILED


def test_the_absence_check_enters_the_workspace_when_the_shell_may_not_be_there():
    provider = Remote({"output/x": b"x"})
    provider.shell_workspace = provider.workspace
    real = provider.run_code
    provider.run_code = lambda handle, code, **kwargs: real(handle, f"cd / && {code}")
    handle = SandboxHandle("s", "/w", "fake")

    assert provider.output_file_absent(handle, "nope") and not provider.output_file_absent(handle, "x")


def next_turn(ctx, provider, **kwargs) -> _LazySandboxHandle:
    """The handle a later turn (or an approval resume) of the same conversation gets: new and empty."""
    return _LazySandboxHandle(
        session_key=ctx.sandbox_session_key, provider=provider, working_dir=ctx.working_dir, **kwargs,
    )


async def test_a_file_rewritten_in_a_later_turn_is_fetched_from_the_live_sandbox(tmp_path):
    provider = Remote()
    turn1 = make_ctx(provider)
    provider.files["output/r.txt"] = b"v1"
    await AgentExecutionService()._register_new_outputs(turn1)
    next_turn(turn1, provider).get()  # turn 2: r.txt is already in the sandbox, so it is not delivered again
    provider.files["output/r.txt"] = b"v2"
    third = next_turn(turn1, provider)

    result = await third.fetch_output_file("r.txt", staging(tmp_path))

    assert result.status is FetchStatus.FETCHED and provider.created == 1 and not third.is_materialized()
    with open(result.path, "rb") as fh:
        assert fh.read() == b"v2"


async def test_without_a_sandbox_nothing_is_created(tmp_path):
    provider = Remote({"output/a.txt": b"a"})
    ctx = make_ctx(provider, materialize=False)

    result = await ctx.sandbox_handle.fetch_output_file("a.txt", staging(tmp_path))

    assert result.status is FetchStatus.GONE and provider.created == 0
    assert not sandbox_session_service.has_session(ctx.sandbox_session_key)


async def test_another_conversations_sandbox_is_never_read(tmp_path):
    provider = Remote({"output/a.txt": b"a"})
    make_ctx(provider)
    other = make_ctx(provider, materialize=False)

    result = await other.sandbox_handle.fetch_output_file("a.txt", staging(tmp_path))

    assert result.status is FetchStatus.GONE and provider.created == 1 and os.listdir(staging(tmp_path)) == []


async def test_a_session_of_another_provider_or_a_shared_key_is_not_read(tmp_path):
    class Other(Remote):
        pass

    provider = Remote({"output/a.txt": b"a"})
    ctx = make_ctx(provider)
    other = await next_turn(ctx, Other({"output/a.txt": b"a"})).fetch_output_file("a.txt", staging(tmp_path))
    shared = _LazySandboxHandle(session_key="thread_987654_user_anonymous", provider=provider,
                                working_dir=ctx.working_dir)
    shared.get()
    anonymous = _LazySandboxHandle(session_key=shared.session_key, provider=provider, working_dir=ctx.working_dir)
    provider.list_files = MagicMock(side_effect=AssertionError("a shared sandbox was read"))
    try:
        not_read = await anonymous.fetch_output_file("a.txt", staging(tmp_path))
    finally:
        sandbox_session_service.evict(shared.session_key)

    assert other.status is FetchStatus.FAILED and not_read.status is FetchStatus.GONE
    assert os.listdir(staging(tmp_path)) == []


async def test_a_switched_chat_service_hides_the_live_sandbox(tmp_path):
    provider = Remote({"output/a.txt": b"a"})
    ctx = make_ctx(provider, materialize=False)
    next_turn(ctx, provider, sandbox_service_id=1, owner=(1, 1)).get()

    result = await next_turn(ctx, provider, sandbox_service_id=2, owner=(1, 1)).fetch_output_file(
        "a.txt", staging(tmp_path))

    assert result.status is FetchStatus.FAILED and os.listdir(staging(tmp_path)) == []


async def test_a_sandbox_that_expired_during_the_turn_is_failed(tmp_path):
    provider = Remote({"output/a.txt": b"a"})
    ctx = make_ctx(provider)
    handle = ctx.sandbox_handle
    handle.invalidate()

    dropped = await handle.fetch_output_file("a.txt", staging(tmp_path))
    provider.files.clear()
    handle.get()  # recreated: the turn's files are not in the new one
    recreated = await handle.fetch_output_file("a.txt", staging(tmp_path))
    provider.files["output/b.txt"] = b"b"
    written_since = await handle.fetch_output_file("b.txt", staging(tmp_path))

    assert dropped.status is FetchStatus.FAILED and recreated.status is FetchStatus.FAILED
    assert written_since.status is FetchStatus.FETCHED


@pytest.mark.parametrize("earlier", [True, False], ids=["earlier-turn", "this-turn"])
async def test_a_sandbox_found_dead_while_reading(tmp_path, earlier):
    provider = Remote({"output/a.txt": b"a"})
    ctx = make_ctx(provider)
    provider.list_files = MagicMock(side_effect=SandboxExpiredError("gone"))
    handle = next_turn(ctx, provider) if earlier else ctx.sandbox_handle

    result = await handle.fetch_output_file("a.txt", staging(tmp_path))

    assert result.status is (FetchStatus.GONE if earlier else FetchStatus.FAILED)


async def test_a_shared_disk_provider_has_nothing_to_fetch(tmp_path):
    ctx = make_ctx(Remote({"output/a.txt": b"a"}, remote=False), materialize=False)

    result = await ctx.sandbox_handle.fetch_output_file("a.txt", staging(tmp_path))

    assert result.status is FetchStatus.LOCAL


@pytest.mark.parametrize("sizes", [None, {}, {"output/big": 1}], ids=["honest-stat", "no-stat", "lying-stat"])
async def test_a_file_over_the_size_limit_is_not_stored(tmp_path, sizes):
    ctx = make_ctx(Remote({"output/big": b"y" * 50}, sizes=sizes))

    with limits_setting(MAX_FILE_BYTES=10):
        result = await ctx.sandbox_handle.fetch_output_file("big", staging(tmp_path))

    assert result.status is FetchStatus.OVER_LIMIT and os.listdir(staging(tmp_path)) == []


@pytest.mark.parametrize("setting", [{"MAX_FILES": 2}, {"MAX_TOTAL_BYTES": 25}], ids=["count", "bytes"])
async def test_the_fetch_counter_is_per_turn_and_does_not_reduce_the_final_delivery(tmp_path, setting):
    ctx = make_ctx(Remote())
    ctx.sandbox_handle._provider.files.update({f"output/f{i}": b"z" * 10 for i in range(3)})

    with limits_setting(**setting):
        statuses = [(await ctx.sandbox_handle.fetch_output_file(f"f{i}", staging(tmp_path))).status
                    for i in range(3)]
    assert statuses == [FetchStatus.FETCHED, FetchStatus.FETCHED, FetchStatus.OVER_LIMIT]

    with limits_setting(MAX_FILES=3, MAX_TOTAL_BYTES=30):
        delivered = await AgentExecutionService()._register_new_outputs(ctx)
    assert len(delivered) == 3 and ctx.outputs_undelivered == 0


async def test_parallel_fetches_share_the_counter(tmp_path):
    ctx = make_ctx(Remote())
    ctx.sandbox_handle._provider.files.update({f"output/f{i}": b"z" for i in range(4)})

    with limits_setting(MAX_FILES=2):
        results = await asyncio.gather(
            *(ctx.sandbox_handle.fetch_output_file(f"f{i}", staging(tmp_path)) for i in range(4))
        )

    assert sorted(r.status.value for r in results) == ["fetched", "fetched", "over_limit", "over_limit"]


async def test_a_slot_that_stays_busy_fails_the_fetch(tmp_path):
    ctx = make_ctx(Remote({"output/a": b"a"}))
    _, slots = pull._executor()
    held = [slots.acquire(blocking=False) for _ in range(16)]
    try:
        with patch.object(pull, "SLOT_WAIT_S", 0.1):
            result = await ctx.sandbox_handle.fetch_output_file("a", staging(tmp_path))
    finally:
        for taken in held:
            if taken:
                slots.release()

    assert result.status is FetchStatus.FAILED and "busy" in result.reason and os.listdir(staging(tmp_path)) == []


def run_fetch(provider, dest, limits, name="a", budget=None):
    return pull.fetch_output_file(
        provider, SandboxHandle("s", "/w", "fake"), name, dest,
        is_output_file=execution._is_remote_output_file, to_relative=execution._remote_workspace_relative,
        budget=budget or FetchBudget(), lease=MagicMock(), chat=False, log_key="k", limits=limits,
    )


@pytest.fixture
def slots():
    """A private pull pool of a given size."""
    made = []

    def make(size: int) -> threading.BoundedSemaphore:
        semaphore = threading.BoundedSemaphore(size)
        pool = ThreadPoolExecutor(max_workers=size)
        patcher = patch.multiple(pull, _pool=pool, _slots=semaphore, _workers=size)
        patcher.start()
        made.append((patcher, pool))
        return semaphore

    yield make
    for patcher, pool in made:
        patcher.stop()
        pool.shutdown(wait=False)


def free(semaphore: threading.BoundedSemaphore) -> int:
    taken = 0
    while semaphore.acquire(blocking=False):
        taken += 1
    for _ in range(taken):
        semaphore.release()
    return taken


@pytest.mark.parametrize("size, held, fetched", [(2, 0, True), (2, 1, False), (3, 1, True), (1, 0, True)])
async def test_a_fetch_leaves_the_last_free_slot_to_deliveries(tmp_path, slots, size, held, fetched):
    semaphore = slots(size)
    for _ in range(held):
        semaphore.acquire()

    with patch.object(pull, "SLOT_WAIT_S", 0.2):
        result = await run_fetch(Remote({"output/a": b"a"}), staging(tmp_path), PullLimits(20, 100, 100, 5))

    assert result.status is (FetchStatus.FETCHED if fetched else FetchStatus.FAILED)
    await asyncio.sleep(0.05)
    assert free(semaphore) == size - held


async def test_failed_attempts_count_against_the_turn(tmp_path):
    ctx = make_ctx(Remote({"output/a": b"a"}))

    with limits_setting(MAX_FILES=2):
        statuses = [(await ctx.sandbox_handle.fetch_output_file(name, staging(tmp_path))).status
                    for name in ("nope", "nope", "a")]

    assert statuses == [FetchStatus.NOT_FOUND, FetchStatus.NOT_FOUND, FetchStatus.OVER_LIMIT]


async def test_after_a_timeout_the_turn_fetches_no_more(tmp_path, slots):
    semaphore = slots(3)
    provider = Remote({"output/a": b"a", "output/b": b"b"})
    provider.gate = threading.Event()
    budget = FetchBudget()
    limits = PullLimits(20, 100, 100, 0.2)
    try:
        first = await run_fetch(provider, staging(tmp_path), limits, budget=budget)
        second = await run_fetch(provider, staging(tmp_path), limits, name="b", budget=budget)
        assert free(semaphore) == 2  # only the hung worker still holds one
    finally:
        provider.gate.set()

    assert first.status is FetchStatus.FAILED and second.status is FetchStatus.FAILED
    assert "earlier fetch" in second.reason and budget.attempts == 1


async def test_a_fetch_waits_for_a_spare_slot(tmp_path, slots):
    semaphore = slots(2)
    semaphore.acquire()  # one delivery running: no spare slot until it ends
    asyncio.get_running_loop().call_later(0.3, semaphore.release)

    result = await run_fetch(Remote({"output/a": b"a"}), staging(tmp_path), PullLimits(20, 100, 100, 5))

    assert result.status is FetchStatus.FETCHED


async def test_a_fetch_that_got_no_slot_is_not_counted(tmp_path, slots):
    semaphore = slots(2)
    semaphore.acquire()
    budget = FetchBudget()
    started = asyncio.get_running_loop().time()

    # The wait never exceeds the time budget.
    result = await run_fetch(Remote({"output/a": b"a"}), staging(tmp_path), PullLimits(1, 100, 100, 0.2),
                             budget=budget)

    assert result.status is FetchStatus.FAILED and budget.attempts == 0 and not budget.timed_out
    assert asyncio.get_running_loop().time() - started < pull.SLOT_WAIT_S
    semaphore.release()
    assert (await run_fetch(Remote({"output/a": b"a"}), staging(tmp_path), PullLimits(1, 100, 100, 5),
                            budget=budget)).status is FetchStatus.FETCHED


async def test_a_delivery_waits_for_a_slot(slots):
    semaphore = slots(1)
    ctx = make_ctx(Remote())
    ctx.sandbox_handle._provider.files["output/a.txt"] = b"a"
    semaphore.acquire()
    asyncio.get_running_loop().call_later(0.3, semaphore.release)

    delivered = await AgentExecutionService()._register_new_outputs(ctx)

    assert [f.filename for f in delivered] == ["a.txt"] and ctx.outputs_undelivered == 0


async def test_a_delivery_that_never_gets_a_slot_reports_it(slots):
    semaphore = slots(1)
    ctx = make_ctx(Remote())
    ctx.sandbox_handle._provider.files["output/a.txt"] = b"a"
    semaphore.acquire()

    with patch.object(pull, "SLOT_WAIT_S", 0.2):
        delivery = await AgentExecutionService()._deliver_pause_outputs(ctx)

    assert delivery == PauseDelivery(skipped=1) and delivery.response_extras() == {"outputs_skipped": 1}


async def test_a_second_delivery_with_the_same_context_registers_nothing_twice():
    ctx = make_ctx(Remote(remote=False), materialize=False)
    with open(os.path.join(ctx.working_dir, "output", "a.txt"), "w") as fh:
        fh.write("a")
    service = AgentExecutionService()

    first = await service._register_new_outputs(ctx)
    second = await service._register_new_outputs(ctx)

    assert [f.filename for f in first] == ["a.txt"] and second == [] and await registered(ctx) == ["a.txt"]


async def test_a_read_past_the_time_budget_fails_and_writes_nothing(tmp_path):
    provider = Remote({"output/a": b"a"})
    provider.gate = threading.Event()
    try:
        result = await run_fetch(provider, staging(tmp_path), PullLimits(20, 100, 100, 0.2))
    finally:
        provider.gate.set()

    assert result.status is FetchStatus.FAILED
    await asyncio.sleep(0.1)  # let the abandoned worker finish
    assert os.listdir(staging(tmp_path)) == []


@pytest.mark.parametrize("failure", ["cannot_bound", "symlink", "read_error", "list_error"])
async def test_failures_are_typed_and_carry_no_provider_text(tmp_path, failure):
    provider = Remote({"output/a": b"a"}, sizes={"output/a": -1} if failure == "symlink" else None)
    errors = {"cannot_bound": NotImplementedError(), "read_error": RuntimeError("SECRET /workspace/x"),
              "list_error": RuntimeError("SECRET /workspace/x")}
    if failure in errors:
        method = "list_files" if failure == "list_error" else "read_file_limited"
        setattr(provider, method, MagicMock(side_effect=errors[failure]))

    result = await run_fetch(provider, staging(tmp_path), PullLimits(20, 100, 100, 5))

    assert result.status is FetchStatus.FAILED and "SECRET" not in result.reason and result.reason
    assert os.listdir(staging(tmp_path)) == []


def _unbounded(provider):
    provider.read_file_limited = MagicMock(side_effect=NotImplementedError())


def _unreadable(provider):
    provider.read_file_limited = MagicMock(side_effect=RuntimeError("boom"))


def _unlistable(provider):
    provider.list_files = lambda handle: []
    provider.run_code = MagicMock(side_effect=RuntimeError("boom"))


@pytest.mark.parametrize("files, sizes, limits, break_it, retry", [
    ({"output/a": b"y" * 50}, None, PullLimits(20, 10, 100, 5), None, pull.Retry.NEVER),
    ({"output/a": b"y" * 50}, {}, PullLimits(20, 10, 100, 5), None, pull.Retry.NEVER),
    ({"output/a": b"y" * 50}, None, PullLimits(20, 0, 10, 5), None, pull.Retry.NEVER),
    ({"output/x/a": b"1", "output/y/a": b"2"}, None, PullLimits(20, 99, 99, 5), None, pull.Retry.NEVER),
    ({"output/a": b"a"}, {"output/a": -1}, PullLimits(20, 99, 99, 5), None, pull.Retry.NEVER),
    ({"output/a": b"a"}, None, PullLimits(20, 99, 99, 5), _unbounded, pull.Retry.NEVER),
    ({"output/a": b"a"}, None, PullLimits(20, 99, 99, 5), _unreadable, pull.Retry.NOW),
    ({"output/a": b"a"}, None, PullLimits(20, 99, 99, 5), _unlistable, pull.Retry.NOW),
], ids=["too-big", "too-big-no-stat", "over-the-turn-total-alone", "several-names", "not-regular", "unbounded",
        "read-error", "unchecked"])
async def test_a_file_not_given_says_when_asking_again_can_work(tmp_path, files, sizes, limits, break_it, retry):
    provider = Remote(files, sizes=sizes)
    if break_it:
        break_it(provider)

    result = await run_fetch(provider, staging(tmp_path), limits)

    assert result.path is None and result.retry is retry, result.reason


@pytest.mark.parametrize("limits", [PullLimits(1, 100, 100, 5), PullLimits(20, 100, 15, 5)], ids=["count", "bytes"])
async def test_a_limit_of_the_turn_is_for_the_next_message(tmp_path, limits):
    provider, budget = Remote({"output/a": b"a" * 10, "output/b": b"b" * 10}), FetchBudget()

    await run_fetch(provider, staging(tmp_path), limits, budget=budget)
    second = await run_fetch(provider, staging(tmp_path), limits, name="b", budget=budget)

    assert second.status is FetchStatus.OVER_LIMIT and second.retry is pull.Retry.NEXT_TURN


async def test_the_sandboxs_output_names_are_listed_redacted_and_capped(monkeypatch):
    provider = Remote({"output/a": b"1", "output/b": b"2", "output/c": b"3"})
    handle = make_ctx(provider).sandbox_handle
    redacted = []
    listing = provider.list_files
    monkeypatch.setattr(
        provider, "list_files", lambda h: redacted.append(chat_guard._REDACTED.get()) or listing(h)
    )
    monkeypatch.setattr(handle, "_chat", True)
    monkeypatch.setattr(pull, "_MAX_LIST_RESULTS", 2)

    assert handle.remote_output_names() == {"a", "b"}
    assert redacted == [True]


# --------------------------------------------------------------------------- delivery at an approval pause


def slow_pull(ctx, release: asyncio.Event):
    async def write_later(_self, _ctx):
        await release.wait()
        with open(os.path.join(ctx.working_dir, "output", "late.txt"), "w") as fh:
            fh.write("x")

    return patch.object(AgentExecutionService, "_pull_outputs", write_later)


@pytest.mark.parametrize("cancel", ["task", "anyio-scope"])
async def test_a_disconnect_during_the_delivery_does_not_lose_the_files(cancel):
    ctx = make_ctx(Remote(), materialize=False)
    release = asyncio.Event()
    service = AgentExecutionService()

    with slow_pull(ctx, release):
        if cancel == "task":
            request = asyncio.ensure_future(service._deliver_pause_outputs(ctx))
            await asyncio.sleep(0.01)
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request
        else:  # how Starlette drops a streaming response
            async with anyio.create_task_group() as group:
                group.start_soon(service._deliver_pause_outputs, ctx)
                await asyncio.sleep(0.01)
                group.cancel_scope.cancel()
        delivery = execution._pause_deliveries[ctx.effective_conv_id]
        release.set()
        await delivery

    assert await registered(ctx) == ["late.txt"] and ctx.effective_conv_id not in execution._pause_deliveries


async def test_the_next_turn_waits_for_a_delivery_still_running_without_a_transaction():
    ctx = make_ctx(Remote(), materialize=False)
    release = asyncio.Event()
    db = MagicMock()

    await execution._wait_for_pause_delivery(ctx.effective_conv_id, db)
    db.commit.assert_not_called()  # nothing running: the transaction is left alone
    with slow_pull(ctx, release):
        request = asyncio.ensure_future(AgentExecutionService()._deliver_pause_outputs(ctx))
        await asyncio.sleep(0.01)
        waiting = asyncio.ensure_future(execution._wait_for_pause_delivery(ctx.effective_conv_id, db))
        await asyncio.sleep(0.01)
        assert not waiting.done()
        db.commit.assert_called_once()
        release.set()
        await waiting

    assert os.listdir(os.path.join(ctx.working_dir, "output")) == ["late.txt"]
    assert [f["filename"] for f in (await request).files_data] == ["late.txt"]


async def test_a_slow_delivery_is_answered_as_pending_and_finishes_on_its_own():
    ctx = make_ctx(Remote(), materialize=False)
    release = asyncio.Event()

    with slow_pull(ctx, release), patch.object(execution, "PAUSE_RESPONSE_WAIT_S", 0.05):
        delivery = await AgentExecutionService()._deliver_pause_outputs(ctx)
        assert delivery == PauseDelivery(pending=True) and delivery.response_extras() == {"files_pending": True}
        running = execution._pause_deliveries[ctx.effective_conv_id]
        release.set()
        await running

    assert await registered(ctx) == ["late.txt"]


@pytest.mark.parametrize("budget, longest", [(0.05, 0.15), (0, 0.2)], ids=["pull-budget", "no-budget"])
async def test_waiting_for_a_delivery_is_bounded_and_never_cancels_it(budget, longest):
    ctx = make_ctx(Remote(), materialize=False)
    release = asyncio.Event()

    with slow_pull(ctx, release), limits_setting(TIME_BUDGET_S=budget), \
            patch.multiple(execution, PAUSE_DELIVERY_MARGIN_S=0.1, PAUSE_DELIVERY_MAX_WAIT_S=0.2,
                           SHUTDOWN_DELIVERY_WAIT_S=0.1, logger=MagicMock()) as _:
        assert execution._delivery_wait_s() == pytest.approx(longest)
        running = AgentExecutionService()._start_pause_delivery(ctx)
        await execution.wait_for_pause_deliveries()  # shutdown
        await execution._wait_for_pause_delivery(ctx.effective_conv_id)  # next turn
        assert not running.done()
        release.set()
        await running

    assert await registered(ctx) == ["late.txt"]


async def test_the_shutdown_wait_does_not_grow_with_the_pull_budget():
    ctx = make_ctx(Remote(), materialize=False)
    release = asyncio.Event()
    assert execution.SHUTDOWN_DELIVERY_WAIT_S <= 10

    with slow_pull(ctx, release), limits_setting(TIME_BUDGET_S=600), \
            patch.object(execution, "SHUTDOWN_DELIVERY_WAIT_S", 0.1):
        running = AgentExecutionService()._start_pause_delivery(ctx)
        async with asyncio.timeout(3):
            await execution.wait_for_pause_deliveries()
        assert not running.done()
        release.set()
        await running


def test_shutdown_waits_for_deliveries_after_the_a2a_runtime_and_before_the_pool():
    import pathlib

    main = (pathlib.Path(execution.__file__).parent.parent / "main.py").read_text(encoding="utf-8")

    assert main.index("await close_runtime()") < main.index("await wait_for_pause_deliveries()") \
        < main.index("await CheckpointerCacheService.close_pool()")


async def test_shutdown_waits_for_a_running_delivery():
    ctx = make_ctx(Remote(), materialize=False)
    release = asyncio.Event()

    with slow_pull(ctx, release):
        running = AgentExecutionService()._start_pause_delivery(ctx)
        asyncio.get_running_loop().call_later(0.2, release.set)
        await execution.wait_for_pause_deliveries()

    assert running.done() and await registered(ctx) == ["late.txt"]


async def test_a_delivery_does_not_keep_the_request_objects():
    ctx = make_ctx(Remote(), materialize=False)
    ctx.sandbox_handle._conversation, ctx.sandbox_handle._db = MagicMock(), MagicMock()

    await AgentExecutionService()._deliver_pause_outputs(ctx)

    assert ctx.sandbox_handle._conversation is None and ctx.sandbox_handle._db is None


async def test_a_delivery_error_is_logged_without_its_text_and_returns_no_files():
    ctx = make_ctx(Remote(), materialize=False)

    async def broken(_self, _ctx):
        raise OSError("SECRET-PATH")

    with patch.object(AgentExecutionService, "_register_new_outputs", broken), \
            patch.object(execution, "logger", MagicMock()) as log:
        assert await AgentExecutionService()._deliver_pause_outputs(ctx) == PauseDelivery(skipped=1)

    logged = str(log.warning.call_args_list)
    assert "OSError" in logged and "SECRET-PATH" not in logged


async def test_a_context_without_a_working_dir_delivers_nothing():
    ctx = SimpleNamespace(working_dir=None, sandbox_handle=None, sandbox_provider=None, outputs_pulled=False,
                          is_chat_turn=False)

    assert await AgentExecutionService()._deliver_pause_outputs(ctx) == PauseDelivery()
