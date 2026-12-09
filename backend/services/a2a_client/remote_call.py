"""One outgoing A2A call, end to end (plan.md AD-13, FR-8..FR-10, FR-15, NFR-5, NFR-6, NFR-8).

:class:`RemoteAgentCall` is the use case behind every A2A tool: it checks the kill switch and the hop limit,
resolves the files to send, serializes per (conversation, connection), reads the remote context, calls the
adapter, materializes returned files, stores the new continuity state, renders the result and emits exactly
one ``a2a.client.call`` log record. Every path returns a string; nothing but ``CancelledError`` escapes.

Decisions worth knowing (each one is also covered by a test):

* **Deadline.** The call budget is ``cfg.call_timeout_s``. ``adapter.send`` bounds itself; its worst case is
  ``deadline_s`` + ``cfg.cancel_timeout_s`` (best-effort CancelTask after a timeout) + ``CLEANUP_MARGIN_S``
  (4 s: its shielded client cleanup). It is therefore given
  ``deadline_s = max(remaining - cancel_timeout_s - CLEANUP_MARGIN_S, MIN_SEND_DEADLINE_S)`` and is never
  wrapped in an outer timeout. Only the waits for the continuity lock and the process semaphore are bounded
  by the budget. The budget is ``min(call_timeout_s, turn.turn_deadline - now)``: ``turn_deadline`` is the agent
  run timeout minus ``TURN_DEADLINE_MARGIN_S``, so late calls end (A2A_TIMEOUT + CancelTask) before the turn guard
  fires; a call started after the deadline is refused locally. Known limit: the deadline is measured from
  ``create_agent``, so a streaming turn that spends more than ``TURN_DEADLINE_MARGIN_S`` before it (e.g. long
  legacy attachment indexing) can still be cut by the stream guard during a call. Real worst case: ``call_timeout_s`` when the budget is large enough; when the wait left
  less than ``MIN_SEND_DEADLINE_S + cancel_timeout_s + CLEANUP_MARGIN_S`` the call can overrun the budget by
  at most that sum (about 15 s with the defaults). An outer guard (step_016) must be at least
  ``call_timeout_s + MIN_SEND_DEADLINE_S + cancel_timeout_s + CLEANUP_MARGIN_S``. The context-rejected retry
  is skipped when the remaining time is below that sum (the stale row is still cleared).
  Continuity DB I/O is also outside the call budget: each read, write or clear can take up to
  ``lock_timeout + statement_timeout`` (2 s + 5 s) plus the engine ``pool_timeout`` to get a connection, and
  a cancelled caller waits up to ``statement_timeout + 5 s`` for an in-flight write. Per call that is up to
  one read, one clear, and one write (a retry adds none): so budget about 3 x (7 s + pool_timeout) extra, plus
  the 10 s cancel wait. The outer-guard formula for step_016 is therefore
  ``call_timeout_s + MIN_SEND_DEADLINE_S + cancel_timeout_s + CLEANUP_MARGIN_S + 3 x (7 s + pool_timeout) + 10 s``.
  The continuity read happens under the lock but before the permit; persist stays under the permit (it must
  precede materialize, and the response bytes are dropped only after materialize).
* **Concurrency.** The process-wide semaphore (``cfg.max_concurrent_calls``, 0 = none, one per event loop) is
  acquired BEFORE outgoing files are read, and held across ``send`` AND ``materialize``; the response bytes
  are dropped from the outcome before the permit is released. That bounds peak memory (queued calls hold no
  file bytes). Lock order: continuity lock, then semaphore.
* **Order after the send.** Continuity is persisted BEFORE files are materialized (it does not depend on
  them), so a failing or cancelled materialize never loses a new pending task id. A materialize failure is
  reported to the model as "files not retrieved" and the rest of the result is still returned.
* **Continuity keys** come only from the turn context (``turn.root_agent_id``, ``turn.conversation_id``), never
  from tool arguments or model output. The key is (conversation, connection): the same connection attached to
  the root agent and to a sub-agent therefore shares ONE remote context within a conversation. App Chat turns
  carry ``turn.expected_session_id`` (the conversation's session at turn start); the store only writes while
  that session is still current, so a turn finishing after a reset cannot restore the old remote context.
* **ERROR / TIMEOUT outcomes never store a ``pending_task_id``**, even when they carry a ``task_id`` (a
  non-terminal stream end): the adapter already tried CancelTask, so that task is dead and replaying its id
  would only be answered with ``A2A_CONTEXT_REJECTED``. If this call had sent a pending id and the task is
  now of unknown state, the pending id is cleared and the context kept. Plain transport failures (no task id
  known: unreachable, auth failed, blocked) leave the stored state untouched.
* **Hop.** The message carries ``turn.hop + 1``; when that exceeds ``cfg.max_hops`` the call is refused
  locally (no adapter call, no files read).
* **Attached files.** Callers without a ``user_id`` (public API key, MCP) cannot send attached
  conversation files, only files produced during this turn (``<working_dir>/output``).
* **Logging.** One INFO record per call: counts, codes, durations, ids of OUR entities and the hop. Never
  message text, file names, URLs, secrets or remote ids.
* Health columns of the connection are never written here (AC-9).
"""

from __future__ import annotations

import asyncio
import os
import time
import weakref
from contextlib import AsyncExitStack
from dataclasses import dataclass, field, replace
from typing import Any, Protocol

from services.a2a_client.card_policy import accepted_input_modes
from services.a2a_client.codes import A2AErrorCode, SkipReason
from services.a2a_client.continuity import (
    ContinuityState,
    ContinuityStore,
    continuity_lock,
)
from services.a2a_client.incoming_files import (
    IncomingFileMaterializer,
    TurnReceiveBudget,
)
from services.a2a_client.outgoing_files import (
    OutgoingFileResolver,
    OutgoingFilesRejected,
)
from services.a2a_client.result_mapping import render_error, render_result
from services.a2a_client.types import (
    A2AConnectionSpec,
    MaterializeReport,
    OutgoingFile,
    OutgoingMessage,
    RemoteFilePart,
    RemoteOutcome,
    RemoteState,
)
from utils.a2a_client_config import A2AClientConfig
from utils.a2a_hops import A2A_HOP_CONTEXT_KEY, read_hop_value
from utils.logger import get_logger

logger = get_logger(__name__)

# Smallest deadline handed to ``adapter.send`` (it must be > 0 and a sub-second stream is useless).
MIN_SEND_DEADLINE_S = 1.0
# Time the adapter may spend on shielded client cleanup after its deadline and the cancel (see its docstring).
CLEANUP_MARGIN_S = 4.0

_TERMINAL_STATES = frozenset(
    {
        RemoteState.COMPLETED,
        RemoteState.FAILED,
        RemoteState.REJECTED,
        RemoteState.CANCELED,
    }
)
_OUTCOME_OF_STATE = {
    RemoteState.COMPLETED: "ok",
    RemoteState.MESSAGE: "ok",
    RemoteState.INPUT_REQUIRED: "input_required",
    RemoteState.AUTH_REQUIRED: "auth_required",
    RemoteState.FAILED: "remote_failed",
    RemoteState.REJECTED: "remote_failed",
    RemoteState.CANCELED: "remote_failed",
    RemoteState.TIMEOUT: "timeout",
    RemoteState.ERROR: "error",
}


# ------------------------------------------------------------------ turn context


TURN_DEADLINE_MARGIN_S = 30.0  # turn work before create_agent + a call's cancel/cleanup overrun


def turn_budget_s() -> float:
    """Seconds of the agent-run guard a turn can still use for A2A calls (run timeout minus a margin)."""
    from tools.stream_guard import AGENT_RUN_TIMEOUT_SECONDS

    return max(float(AGENT_RUN_TIMEOUT_SECONDS) - TURN_DEADLINE_MARGIN_S, 1.0)


def _list_output(working_dir: str | None) -> frozenset[str]:
    if not working_dir:
        return frozenset()
    try:
        return frozenset(os.listdir(os.path.join(working_dir, "output")))
    except OSError:
        return frozenset()


@dataclass(frozen=True, eq=False)
class A2ATurnContext:
    """Server-side facts of one agent turn, shared by the root agent's and its sub-agents' A2A tools.

    Nothing here comes from model output. ``warned`` is the per-turn de-duplication set of warnings.
    """

    app_id: int
    root_agent_id: int
    conversation_id: int | None
    continuity_enabled: bool
    # One budget per turn and event loop (see ``TurnReceiveBudget``).
    receive_budget: TurnReceiveBudget = field(repr=False)
    user_context: dict | None = field(default=None, repr=False)
    working_dir: str | None = None
    pre_turn_output: frozenset[str] = frozenset()
    hop: int = 0
    warned: set = field(default_factory=set, compare=False, repr=False)
    # App Chat: the conversation's session_id at turn start (fences the continuity write against a reset).
    expected_session_id: str | None = None
    # ``time.monotonic()`` instant after which the agent-run guard may cut the turn; ``None`` = unbounded.
    turn_deadline: float | None = None

    @classmethod
    async def abuild(
        cls,
        agent: Any,
        user_context: dict | None,
        working_dir: str | None,
        conversation_id: int | None,
        cfg: A2AClientConfig,
        *,
        session_id: str | None = None,
    ) -> A2ATurnContext:
        """``build`` with the output-directory listing done off the event loop."""
        pre = await asyncio.to_thread(_list_output, working_dir)
        return cls.build(
            agent,
            user_context=user_context,
            working_dir=working_dir,
            conversation_id=conversation_id,
            cfg=cfg,
            session_id=session_id,
            pre_turn_output=pre,
        )

    @classmethod
    def build(
        cls,
        agent: Any,
        user_context: dict | None,
        working_dir: str | None,
        conversation_id: int | None,
        cfg: A2AClientConfig,
        *,
        session_id: str | None = None,
        pre_turn_output: frozenset[str] | None = None,
    ) -> A2ATurnContext:
        """Build the context once per turn. ``agent`` is the ROOT agent of the turn.

        ``continuity_enabled`` = the root agent has memory and the turn belongs to a conversation.
        ``hop`` is read (validated) from ``user_context[A2A_HOP_CONTEXT_KEY]``; a malformed value reads as
        above any limit, so outgoing calls are refused.
        """
        pre = pre_turn_output if pre_turn_output is not None else _list_output(working_dir)
        hop = 0
        if user_context and A2A_HOP_CONTEXT_KEY in user_context:
            hop = read_hop_value(user_context[A2A_HOP_CONTEXT_KEY])
        return cls(
            app_id=agent.app_id,
            root_agent_id=agent.agent_id,
            conversation_id=conversation_id,
            continuity_enabled=bool(getattr(agent, "has_memory", False))
            and conversation_id is not None,
            receive_budget=TurnReceiveBudget(cfg),
            user_context=user_context,
            working_dir=working_dir,
            pre_turn_output=pre,
            hop=hop,
            expected_session_id=session_id,
            turn_deadline=time.monotonic() + turn_budget_s(),
        )


# ---------------------------------------------------------------- collaborators


class SendsMessages(Protocol):
    async def send(
        self, spec: A2AConnectionSpec, msg: OutgoingMessage, *, deadline_s: float
    ) -> RemoteOutcome: ...


_SEMAPHORES: weakref.WeakKeyDictionary[Any, tuple[int, asyncio.Semaphore]] = (
    weakref.WeakKeyDictionary()
)


def _process_semaphore(limit: int) -> asyncio.Semaphore | None:
    """The call semaphore of the running event loop (``None`` when the limit is 0 = unlimited)."""
    if limit <= 0:
        return None
    loop = asyncio.get_running_loop()
    entry = _SEMAPHORES.get(loop)
    if entry is None or entry[0] != limit:
        entry = (limit, asyncio.Semaphore(limit))
        _SEMAPHORES[loop] = entry
    return entry[1]


@dataclass
class _Record:
    """Fields of the single ``a2a.client.call`` log record."""

    app_id: int
    agent_id: int
    connection_id: int
    conversation_id: int | None
    hop: int
    state: str = "none"
    outcome: str = "unknown"
    error_code: str = ""
    files_sent: int = 0
    bytes_sent: int = 0
    files_received: int = 0
    files_skipped: int = 0
    bytes_received: int = 0
    error_class: str = ""

    def note(self, outcome: RemoteOutcome) -> None:
        """Remember what the remote answered, so even a cancelled call's record shows it was reached."""
        self.state = outcome.state.value
        self.outcome = _OUTCOME_OF_STATE.get(outcome.state, "error")
        self.error_code = outcome.error_code.value if outcome.error_code else ""


# ------------------------------------------------------------------- use case


class RemoteAgentCall:
    """Runs one A2A tool invocation. Collaborators are injected, so tests need no network or database."""

    def __init__(
        self,
        adapter: SendsMessages,
        continuity: ContinuityStore,
        resolver: OutgoingFileResolver,
        materializer: IncomingFileMaterializer,
        cfg: A2AClientConfig,
    ) -> None:
        self._adapter = adapter
        self._continuity = continuity
        self._resolver = resolver
        self._materializer = materializer
        self._cfg = cfg

    async def run(
        self,
        spec: A2AConnectionSpec,
        turn: A2ATurnContext,
        message: str,
        files: list[str] | None = None,
        *,
        tool_name: str | None = None,
    ) -> str:
        """Send ``message`` (and the referenced ``files``) to the remote agent and return the tool result.

        ``files`` are base names or file ids: this conversation's attached files (only for callers with a
        ``user_id``; public API / MCP callers without one can only send files produced during this turn) and
        files this turn wrote to its output folder.
        """
        started = time.monotonic()
        rec = _Record(
            app_id=spec.app_id,
            agent_id=turn.root_agent_id,
            connection_id=spec.connection_id,
            conversation_id=turn.conversation_id,
            hop=turn.hop + 1,
        )
        try:
            return await self._run(
                spec, turn, message, list(files or []), tool_name, rec, started
            )
        except asyncio.CancelledError:
            rec.outcome = "cancelled"
            raise
        except Exception as exc:  # noqa: BLE001 - never raise into the agent loop; class name only
            rec.outcome = "internal_error"
            rec.error_class = type(exc).__name__
            return render_error(A2AErrorCode.A2A_PROTOCOL_ERROR)
        finally:
            self._log(rec, started)

    # ----------------------------------------------------------- orchestration

    async def _run(
        self,
        spec: A2AConnectionSpec,
        turn: A2ATurnContext,
        message: str,
        files: list[str],
        tool_name: str | None,
        rec: _Record,
        started: float,
    ) -> str:
        cfg = self._cfg
        if not cfg.enabled:  # kill switch, re-checked at call time
            return self._refuse(rec, "disabled", A2AErrorCode.A2A_CLIENT_DISABLED)
        if rec.hop > cfg.max_hops:  # FR-15: no network, no file reads
            return self._refuse(rec, "hop_limit", A2AErrorCode.A2A_HOP_LIMIT)
        if files and not spec.send_files_enabled:
            return self._refuse(
                rec,
                "file_rejected",
                A2AErrorCode.A2A_FILE_REJECTED,
                [(f, A2AErrorCode.A2A_FILE_REJECTED) for f in files],
            )
        budget = cfg.call_timeout_s
        if turn.turn_deadline is not None:
            # The agent-run guard cuts the whole turn: end this call (with its CancelTask) before it does.
            budget = min(budget, turn.turn_deadline - started)
        if budget <= 0:
            return self._refuse(rec, "timeout", A2AErrorCode.A2A_TIMEOUT)
        end = started + budget

        async with AsyncExitStack() as held:
            if turn.continuity_enabled:
                lock = continuity_lock(turn.conversation_id, spec.connection_id)
                if not await self._acquire(lock, end):
                    return self._refuse(rec, "timeout", A2AErrorCode.A2A_TIMEOUT)
                held.callback(lock.release)
            state: ContinuityState | None = None
            if (
                turn.continuity_enabled
            ):  # DB read under the lock, before taking a permit
                state = await self._continuity.get(
                    turn.root_agent_id, turn.conversation_id, spec.connection_id
                )
            sem = _process_semaphore(cfg.max_concurrent_calls)
            if sem is not None:
                if not await self._acquire(sem, end):
                    return self._refuse(rec, "timeout", A2AErrorCode.A2A_TIMEOUT)
                held.callback(sem.release)
            return await self._exchange(
                spec, turn, message, files, tool_name, rec, end, state
            )

    async def _exchange(
        self,
        spec: A2AConnectionSpec,
        turn: A2ATurnContext,
        message: str,
        files: list[str],
        tool_name: str | None,
        rec: _Record,
        end: float,
        state: ContinuityState | None,
    ) -> str:
        """Everything that runs while the lock and the permit are held (``state`` was read before the permit)."""
        cfg = self._cfg
        out_files, refusal = await self._resolve_files(spec, turn, files, rec, end)
        if refusal is not None:
            return refusal
        outcome = await self._send(spec, turn, message, out_files, state, end, rec)
        if (
            outcome.error_code is A2AErrorCode.A2A_CONTEXT_REJECTED
            and state is not None
        ):
            # The stored ids are stale: always drop the row; only the re-send depends on the time left.
            await self._continuity.clear(
                turn.root_agent_id, turn.conversation_id, spec.connection_id
            )
            state = None
            if end - time.monotonic() >= self._retry_floor:
                outcome = await self._send(
                    spec, turn, message, out_files, None, end, rec
                )
        out_files = []  # sent bytes are no longer needed

        if (
            turn.continuity_enabled
        ):  # before materialize: it does not depend on the files
            await self._persist(spec, turn, state, outcome, rec)

        report: MaterializeReport | None = None
        if outcome.files:
            report = await self._materialize(
                outcome.files, spec, turn, tool_name, rec, end
            )
            # Drop the response bytes before the permit is released (peak-memory bound).
            outcome = replace(outcome, files=())

        if report is not None:
            rec.files_received = len(report.saved)
            rec.files_skipped = len(report.skipped)
            rec.bytes_received = sum(size for _, _, size in report.saved)
        return render_result(
            outcome, report, connection_name=spec.name, max_chars=cfg.max_result_chars
        )

    @property
    def _retry_floor(self) -> float:
        return MIN_SEND_DEADLINE_S + self._cfg.cancel_timeout_s + CLEANUP_MARGIN_S

    async def _resolve_files(
        self,
        spec: A2AConnectionSpec,
        turn: A2ATurnContext,
        files: list[str],
        rec: _Record,
        end: float,
    ) -> tuple[list[OutgoingFile], str | None]:
        """``(files, None)`` or ``([], refusal text)``. Runs under the permit, so queued calls hold no bytes."""
        if not files:
            return [], None
        try:
            async with asyncio.timeout(max(end - time.monotonic(), 0.001)):
                out_files = await self._resolver.resolve(
                    files,
                    root_agent_id=turn.root_agent_id,
                    user_context=turn.user_context,
                    conversation_id=turn.conversation_id,
                    working_dir=turn.working_dir,
                    pre_turn_output=turn.pre_turn_output,
                    accepted_modes=accepted_input_modes(
                        spec.card_info, spec.selected_skill_ids
                    ),
                )
        except OutgoingFilesRejected as exc:
            codes = {code for _, code in exc.problems}
            top = (
                next(iter(codes)) if len(codes) == 1 else A2AErrorCode.A2A_FILE_REJECTED
            )
            return [], self._refuse(rec, "file_rejected", top, exc.problems)
        except TimeoutError:
            return [], self._refuse(rec, "timeout", A2AErrorCode.A2A_TIMEOUT)
        rec.files_sent = len(out_files)
        rec.bytes_sent = sum(len(f.data) for f in out_files)
        return out_files, None

    async def _materialize(
        self,
        parts: tuple[RemoteFilePart, ...],
        spec: A2AConnectionSpec,
        turn: A2ATurnContext,
        tool_name: str | None,
        rec: _Record,
        end: float,
    ) -> MaterializeReport:
        """Save returned files; a failure becomes a "not retrieved" report, never an exception."""
        budget_s = max(
            min(self._cfg.receive_time_budget_s, end - time.monotonic()), 0.0
        )
        try:
            return await self._materializer.materialize(
                parts,
                working_dir=turn.working_dir,
                spec=spec,
                tool_name=tool_name or spec.tool_name,
                budget=turn.receive_budget,
                deadline=time.monotonic() + budget_s,
            )
        except Exception as exc:  # noqa: BLE001 - class name only; the call result must still be returned
            rec.error_class = type(exc).__name__
            # Some files may already have been saved before the failure: do not claim all failed.
            return MaterializeReport(
                skipped=[("some files may have been saved", SkipReason.WRITE_FAILED)]
            )

    async def _acquire(
        self, primitive: asyncio.Lock | asyncio.Semaphore, end: float
    ) -> bool:
        """Acquire within the call budget; ``False`` when the budget ran out first."""
        try:
            async with asyncio.timeout(max(end - time.monotonic(), 0.001)):
                await primitive.acquire()
        except TimeoutError:
            return False
        return True

    async def _send(
        self,
        spec: A2AConnectionSpec,
        turn: A2ATurnContext,
        message: str,
        out_files: list[OutgoingFile],
        state: ContinuityState | None,
        end: float,
        rec: _Record,
    ) -> RemoteOutcome:
        cfg = self._cfg
        remaining = end - time.monotonic()
        if remaining <= 0:
            outcome = RemoteOutcome(
                state=RemoteState.TIMEOUT, error_code=A2AErrorCode.A2A_TIMEOUT
            )
        else:
            # send() bounds itself and may spend cancel_timeout_s + cleanup on top of its deadline.
            deadline_s = max(
                remaining - cfg.cancel_timeout_s - CLEANUP_MARGIN_S,
                MIN_SEND_DEADLINE_S,
            )
            msg = OutgoingMessage(
                text=message,
                files=tuple(out_files),
                context_id=state.context_id if state else None,
                task_id=state.pending_task_id if state else None,
                hop=turn.hop + 1,
            )
            outcome = await self._adapter.send(spec, msg, deadline_s=deadline_s)
        rec.note(outcome)
        return outcome

    async def _persist(
        self,
        spec: A2AConnectionSpec,
        turn: A2ATurnContext,
        prior: ContinuityState | None,
        outcome: RemoteOutcome,
        rec: _Record,
    ) -> None:
        """Store the continuity state after a call (best effort; see the module docstring)."""
        agent_id, conv, conn = (
            turn.root_agent_id,
            turn.conversation_id,
            spec.connection_id,
        )
        ctx = outcome.context_id or (prior.context_id if prior else "")
        if outcome.state in (RemoteState.TIMEOUT, RemoteState.ERROR):
            # Never store a pending id from a failed call (its task was cancelled). Clear a stale one.
            if outcome.task_id and prior is not None and prior.pending_task_id and ctx:
                await self._continuity.save(
                    agent_id, conv, conn, ctx, None, turn.expected_session_id
                )
            return
        waiting = outcome.state in (
            RemoteState.INPUT_REQUIRED,
            RemoteState.AUTH_REQUIRED,
        )
        if not ctx:
            if waiting and outcome.task_id:
                logger.warning("a2a.client.context outcome=no_context")
            return
        pending = (outcome.task_id or None) if waiting else None
        # Terminal states clear the pending task; a direct MESSAGE reply stores the context only.
        await self._continuity.save(
            agent_id, conv, conn, ctx, pending, turn.expected_session_id
        )

    # ------------------------------------------------------------------ helpers

    @staticmethod
    def _refuse(
        rec: _Record,
        outcome: str,
        code: A2AErrorCode,
        problems: list[tuple[str, A2AErrorCode]] | None = None,
    ) -> str:
        rec.outcome = outcome
        rec.error_code = code.value
        return render_error(code, problems)

    @staticmethod
    def _log(rec: _Record, started: float) -> None:
        fields = {
            "app_id": rec.app_id,
            "agent_id": rec.agent_id,
            "connection_id": rec.connection_id,
            "conversation_id": rec.conversation_id,
            "state": rec.state,
            "outcome": rec.outcome,
            "error_code": rec.error_code,
            "latency_ms": round((time.monotonic() - started) * 1000.0, 1),
            "files_sent": rec.files_sent,
            "bytes_sent": rec.bytes_sent,
            "files_received": rec.files_received,
            "files_skipped": rec.files_skipped,
            "bytes_received": rec.bytes_received,
            "hop": rec.hop,
        }
        if rec.error_class:
            fields["error_class"] = rec.error_class
        text = "a2a.client.call " + " ".join(f"{k}={v}" for k, v in fields.items())
        logger.info(text, extra=fields)
