import os
import asyncio
from dataclasses import dataclass
import ast
import contextvars
import functools
import itertools
import json
import posixpath
import shutil
import threading
import uuid
from contextlib import nullcontext
from datetime import datetime
from time import monotonic
from typing import TYPE_CHECKING, List, Dict, Any, Optional, Callable
from concurrent.futures import ThreadPoolExecutor
import anyio
from fastapi import UploadFile, HTTPException
from sqlalchemy.orm import Session

from models.agent import Agent
from models.ocr_agent import OCRAgent
from utils.app_block import AppAdminBlockedError, ensure_app_not_blocked
from services.agent_execution_context import (
    AgentExecutionContext,
    TurnCompleted,
    TurnCompletedHook,
    TurnOutcome,
    is_chat_turn,
    notify_before_model,
    tracing_kwargs,
)
from services.agent_metrics_collector import AgentMetricsCollector
from services.agent_metrics_recorder import record_agent_execution
from langgraph.errors import GraphRecursionError
from services.internal_chat.errors import (
    STEP_LIMIT_ERROR_CODE, STEP_LIMIT_MESSAGE, ChatConversationBusyError, ChatStepLimitError,
)
from services.internal_chat.resolved_config import InternalChatSessionError
from tools.PDFTools import extract_text_from_pdf, convert_pdf_to_images, check_pdf_has_text
from tools.ocrAgentTools import (
    convert_image_to_base64,
    extract_text_from_image,
    format_data_with_text_llm,
    format_data_from_vision,
    get_data_from_extracted_text,
    get_document_data_from_pages
)
from tools.aiServiceTools import get_llm
from tools.outputParserTools import create_model_from_json_schema
from services.agent_service import AgentService
from services.file_management_service import FileManagementService
from services.session_management_service import SessionManagementService
from repositories.agent_execution_repository import AgentExecutionRepository
from utils.logger import get_logger
from utils.turn_failure_log import chat_failure_summary, log_turn_failure
from utils.service_lifecycle import ServiceRetiredError, agent_turn_context_kwargs, service_call_context
from utils.config import get_app_config
from utils.path_safety import UnsafePathError, resolve_within
import config as settings
from services.chat_attachment_service import ATTACHMENT_INDEXING_TIMEOUT_SECONDS
from utils.async_files import write_temp_file
from tools.stream_guard import AGENT_RUN_TIMEOUT_SECONDS
from tools.sandbox.chat_guard import redacted_logs
from models.hitl_approval import ApprovalChannel, ApprovalStatus, HITLApproval
from services import hitl_approval_service as approvals
from repositories.hitl_approval_repository import HITLApprovalRepository
from repositories.repository_repository import RepositoryRepository

if TYPE_CHECKING:
    from services.internal_chat.resolved_config import ResolvedChatConfig
    from services.sandbox_output_pull import FetchResult

logger = get_logger(__name__)

_IMAGE_FILE_TYPES = {"image"}
_AGENT_NOT_FOUND = "Agent not found"


class AgentUnavailableError(HTTPException):
    """404 raised when the agent is missing or may not run this turn (same wire format as before)."""

    def __init__(self) -> None:
        super().__init__(status_code=404, detail=_AGENT_NOT_FOUND)


def finish_if_agent_unavailable(db, approval_id: str, exc: BaseException) -> bool:
    """Terminally cancel a claimed approval whose resume failed because the agent is unavailable.

    Releasing it would make the expiry sweep retry a permanent failure forever. Returns True if handled.
    """
    if not isinstance(exc, (AgentUnavailableError, AppAdminBlockedError)):
        return False
    approvals.finish(db, approval_id, ApprovalStatus.CANCELLED, reason="agent_unavailable", error=str(exc.detail))
    return True
_CONTENT_IN_RAG_NOTE = (
    "[Content indexed in this conversation's knowledge base; "
    "relevant passages are retrieved automatically.]"
)
_WORKSPACE_INPUT_DIR = "input"
_WORKSPACE_WORK_DIR = "work"
_WORKSPACE_OUTPUT_DIR = "output"
_REMOTE_WORKSPACE_PREFIXES = (
    "/workspace/",
    "workspace/",
    "/home/user/workspace/",
    "home/user/workspace/",
    # Daytona's default sandbox user is `daytona`, with DAYTONA_WORKSPACE
    # (default "workspace") resolved relative to that user's home directory
    # — confirmed via a live sandbox: `pwd` -> /home/daytona/workspace.
    # Without this prefix, output files written by a Daytona-backed agent
    # are never recognized as "inside output/" (list_files() returns the
    # full unstripped absolute path), so they're silently never synced/
    # pulled or turned into a real download link for the user.
    "/home/daytona/workspace/",
    "home/daytona/workspace/",
)


class _LazySandboxHandle:
    """Proxy that creates the conversation sandbox on first runtime use."""

    def __init__(
        self,
        *,
        session_key: str,
        provider: Any,
        working_dir: str,
        conversation: Any = None,
        db: Session | None = None,
        processed_files: list[dict] | None = None,
        tmp_base: str | None = None,
        sandbox_service_id: int | None = None,
        skills_loader: Callable[[Any], None] | None = None,
        owner: tuple | None = None,
        on_create_failed: Callable[[], None] | None = None,
        chat: bool = False,
    ) -> None:
        self._chat = chat
        self._lease_lock = threading.Lock()  # guards the three lease fields only; never held across I/O
        self._lease_state = "none"  # none | taking | held
        self._turn_closed = False
        # ``(app_id, user_id | None)`` for the per-user / per-App session limits of SandboxSessionService.
        self._owner = owner
        # Called (never raising) when the sandbox could not be created at first use (Chat: turn flag -> false).
        self._on_create_failed = on_create_failed
        self.session_key = session_key
        self.working_dir = working_dir
        self.provider_name = getattr(provider, "PROVIDER_NAME", None) or getattr(
            provider, "provider_name", "unknown"
        )
        self._provider = provider
        self._conversation = conversation
        self._db = db
        self._processed_files = processed_files or []
        self._tmp_base = tmp_base or ""
        self._handle = None
        self._remote_pre_existing_files: set = set()
        self._remote_inputs_prepared = False
        self._fetch_budget = None  # FetchBudget of this turn, created by the first fetch_output_file
        self._expired_this_turn = False  # invalidate() ran: files of this turn may be gone with that sandbox
        # Files a tool added to input/ during the turn (e.g. get_repository_file): (filename, abs_path).
        # Pushed with the uploads when the sandbox is first prepared, and again after a recreation.
        self._staged_inputs: list[tuple[str, str]] = []
        self._lock = threading.RLock()
        # The resolved SandboxService.service_id this handle's provider was
        # built from (None when falling back to the system env-var default).
        # Persisted alongside sandbox state so cleanup/reaper paths can later
        # rebuild a provider with the same tenant credentials instead of
        # falling back to zero-credential env defaults.
        self.sandbox_service_id = sandbox_service_id
        # optional hook invoked from get() right after a *fresh*
        # underlying SandboxHandle is resolved (first use, or recreation after
        # invalidate()). Takes the resolved SandboxHandle and re-activates
        # whatever this proxy's own "previously active" registry says should be
        # active — see _active_skill_registry below.
        self._skills_loader = skills_loader
        # name -> skill_id of every skill successfully (or
        # degraded-but-usable) activated on THIS session, across however many
        # underlying SandboxHandle recreations happen *within a single turn*.
        # IMPORTANT (F4 carry-over): despite the "session" language, the scope
        # of this registry is actually only "for the duration of this turn" —
        # `_LazySandboxHandle` itself is reconstructed fresh on every call to
        # `execute_agent_chat_with_file_refs`/`_prepare_turn` (see the
        # construction site below), so this registry does NOT persist across
        # separate agent-execution turns. A skill activated in turn N, with
        # the sandbox expiring in a later turn M > N, is only replayed here if
        # it was *also* (re)activated at some point during turn M itself —
        # otherwise it silently isn't replayed by this mechanism (it still
        # self-heals on the next explicit `load_skill` call for that skill,
        # so this is a gap, not a crash). Moving this registry onto the
        # session-keyed entry in `sandbox_session_service.py` (mirroring how
        # `SandboxHandle` itself is cached there) would close this gap, but
        # was judged too large to fold into this fix round without touching
        # that module's locking/eviction logic — deferred.
        # Kept on the proxy — not SandboxHandle.active_skills, which lives on
        # the underlying handle and is empty again after every recreate — so
        # it is the durable source of truth get() replays against a fresh
        # handle *within this turn*.
        self._active_skill_registry: Dict[str, int] = {}
        # name -> last re-activation error detail, so a future caller
        # (e.g. tools/skill_tools.py, duck-typing this attribute) can surface a
        # re-activation failure on the next load_skill/read_skill_file result
        # instead of it being silently swallowed. Never raised/logged-only.
        self.skill_reactivation_errors: Dict[str, str] = {}

    @property
    def sandbox_id_if_created(self) -> str | None:
        return getattr(self._handle, "sandbox_id", None)

    @property
    def sandbox_id(self) -> str:
        return self.get().sandbox_id

    @property
    def pre_existing_remote_files(self) -> set:
        return set(self._remote_pre_existing_files)

    def is_materialized(self) -> bool:
        return self._handle is not None

    # Marker used by the sandbox tools to recognise this proxy (a bare ``MagicMock`` also answers any attribute).
    _is_lazy_sandbox_proxy = True

    def _take_turn_lease(self) -> None:
        """Hold an active-use lease on the session from its first materialisation to the end of the turn.

        Lazy handles never hold the outer turn lease, so without this a sandbox looks idle between two tool calls
        of a running turn (and could be evicted by the owner limits or reaped — e.g. a slow model thinking longer
        than ``SANDBOX_IDLE_TIMEOUT_S`` between two tool calls). Chat and agent turns alike. Released exactly once
        by :meth:`release_turn_lease` (``_end_sandbox_turn``), on every exit path.

        The lease state has its OWN lock (``_lease_lock``), never held across I/O, and is separate from the
        proxy's ``_lock`` (held by ``get()`` during sandbox creation): the release path runs on the event loop and
        must never wait for that. Once the turn has been released (``_turn_closed``) no lease is taken any more
        (an abandoned tool thread recovering later would otherwise pin the session forever).
        """
        with self._lease_lock:
            if self._turn_closed or self._lease_state != "none":
                return
            self._lease_state = "taking"
        taken = False
        try:
            from services.sandbox_session_service import sandbox_session_service as _sss

            # conversation=None: this can run on a tool thread; the persisted-state helpers use the key's id.
            taken = bool(_sss.begin_use(
                self.session_key,
                conversation=None,
                db=None,
                expected_seconds=int(AGENT_RUN_TIMEOUT_SECONDS),
                sandbox_service_id=self.sandbox_service_id,
            ))
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not take the sandbox turn lease (key=%s, %s)", self.session_key, type(exc).__name__)
        with self._lease_lock:
            closed = self._turn_closed
            self._lease_state = "held" if (taken and not closed) else "none"
        if taken and closed:
            # The turn was released while we were taking it: nobody else will end this use.
            try:
                from services.sandbox_session_service import sandbox_session_service as _sss

                _sss.end_use(self.session_key, conversation=None, db=None,
                             sandbox_service_id=self.sandbox_service_id)
            except Exception:  # noqa: BLE001
                pass

    def release_turn_lease(self) -> bool:
        """Close the turn: True exactly once if a lease is held (the caller then calls ``end_use``).

        Takes only ``_lease_lock`` (never ``_lock``): safe on the event loop even while ``get()`` is creating a
        sandbox on a tool thread. After this no new lease is ever taken.
        """
        with self._lease_lock:
            self._turn_closed = True
            held = self._lease_state == "held"
            if held:
                self._lease_state = "none"
        return held

    def get_if_created(self) -> Any | None:
        return self._handle

    async def fetch_output_file(self, name: str, dest_dir: str) -> "FetchResult":
        """Copy one ``output/`` file of the remote sandbox to ``dest_dir``, in the middle of the turn.

        The handle is new on every turn and approval resume, so a sandbox left by an earlier turn is looked up in
        this process's sessions (conversation sandboxes only); none is ever created, resumed or shared across
        keys. Same ``SANDBOX_PULL_*`` limits, slots, lease and session key as the turn-end pull, with its own
        per-turn counter.

        What the caller may do with a file it wants to save (no sandbox handle at all = no code interpreter, as
        ``LOCAL``):

        * ``FETCHED``: use the fetched copy.
        * ``LOCAL``: shared-disk provider, the local output files are current.
        * ``NOT_FOUND`` (checked, not in the sandbox) or ``GONE`` (the sandbox of earlier turns is not here any
          more): a local copy may be used, saying it is the last delivered version.
        * ``OVER_LIMIT`` or ``FAILED``: refuse generated files, a newer one may exist.

        After a process restart (or when another worker holds the sandbox) there is no session to look into and no
        way to tell whether one existed: the result is ``GONE``, so that files of earlier turns can still be saved.
        A sandbox that expired during this turn is ``FAILED``.
        """
        from services.sandbox_output_pull import FetchBudget, FetchResult, FetchStatus, Retry, fetch_output_file
        from services.sandbox_session_service import sandbox_session_service as _sss

        if not self._provider.requires_file_sync:
            return FetchResult(FetchStatus.LOCAL)
        handle = self.get_if_created()
        earlier_turn = handle is None
        if earlier_turn:
            if self._expired_this_turn:
                return FetchResult(
                    FetchStatus.FAILED, reason="the sandbox expired during this turn", retry=Retry.NEXT_TURN
                )
            # Only a conversation's sandbox is looked into: other keys can be shared by several callers, so what
            # they hold is nobody's earlier turn in particular.
            if not self.session_key.startswith("conv_"):
                return FetchResult(FetchStatus.GONE)
            handle = _sss.get_live(
                self.session_key, self._provider,
                sandbox_service_id=self.sandbox_service_id, owner=self._owner,
            )
            if handle is None:
                if _sss.has_session(self.session_key):
                    return FetchResult(FetchStatus.FAILED, reason="the sandbox could not be checked")
                return FetchResult(FetchStatus.GONE)
        if self._fetch_budget is None:
            self._fetch_budget = FetchBudget()

        def lease():
            return _sss.use(self.session_key, conversation=None, db=None, expected_seconds=30,
                            sandbox_service_id=self.sandbox_service_id)

        return await fetch_output_file(
            self._provider, handle, name, dest_dir,
            is_output_file=_is_remote_output_file, to_relative=_remote_workspace_relative,
            budget=self._fetch_budget, lease=lease, chat=self._chat, log_key=str(self.session_key),
            earlier_turn=earlier_turn, replaced=self._expired_this_turn,
        )

    def remote_output_names(self) -> set:
        """Names the remote sandbox has under ``output/``; empty for a shared disk or no sandbox yet.

        Never creates a sandbox: this turn's, or the live one of the conversation. Blocking.
        """
        from services.sandbox_output_pull import _MAX_LIST_RESULTS
        from services.sandbox_session_service import sandbox_session_service as _sss

        if not self._provider.requires_file_sync:
            return set()
        handle = self.get_if_created()
        if handle is None and self.session_key.startswith("conv_"):
            handle = _sss.get_live(
                self.session_key, self._provider,
                sandbox_service_id=self.sandbox_service_id, owner=self._owner,
            )
        if handle is None:
            return set()
        with _sss.use(self.session_key, conversation=None, db=None, expected_seconds=30,
                      sandbox_service_id=self.sandbox_service_id) as leased:
            if leased is False:
                return set()
            with redacted_logs(self._chat):
                listed = list(itertools.islice(self._provider.list_files(handle), _MAX_LIST_RESULTS))
            return {
                os.path.basename(_remote_workspace_relative(path)) for path in listed if _is_remote_output_file(path)
            }

    def detach_from_request(self) -> None:
        """Forget the request's ORM objects, for work that may outlive the request (persistence uses the key)."""
        self._conversation = None
        self._db = None

    def invalidate(self) -> None:
        """Drop the cached handle and evict the underlying session.

        Call this after a :class:`~tools.sandbox.provider.SandboxExpiredError`
        so that the *next* call to :meth:`get` (or any proxied attribute
        access) rebuilds a fresh sandbox instead of returning the same dead
        cached handle. Without this, retrying against this same
        ``_LazySandboxHandle`` instance keeps raising ``SandboxExpiredError``
        forever, since neither ``get()`` nor ``SandboxSessionService`` on its
        own resets this proxy's private ``_handle``.
        """
        with self._lock:
            self._expired_this_turn = True
            self._handle = None
            self._remote_inputs_prepared = False
            self._remote_pre_existing_files = set()
        with self._lease_lock:
            if self._lease_state == "held":
                self._lease_state = "none"  # the evicted entry took its lease with it; get() takes a new one (if open)
        try:
            from services.sandbox_session_service import sandbox_session_service as _sss

            _sss.evict(self.session_key)
        except Exception:
            logger.debug(
                "sandbox_session_service.evict failed for %s during invalidate()",
                self.session_key,
                exc_info=not self._chat,
            )
        # Deliberately NOT clearing _active_skill_registry / skill_reactivation_errors
        # here: that registry is what get() replays against the fresh
        # underlying handle the *next* time it materialises one — it must survive
        # exactly the recreation invalidate() sets up.

    def _exc_text(self, exc: BaseException) -> str:
        """Exception text for logs: class name only on a Chat turn (provider text can echo user data)."""
        return type(exc).__name__ if self._chat else str(exc)

    def _record_active_skill(self, name: str, skill_id: int) -> None:
        """Record *name* (id=``skill_id``) as successfully activated this session.

        Called by ``_LazySandboxProvider.ensure_skill`` after a non-``failed``
        activation result. Deliberately kept on the proxy, not
        ``SandboxHandle.active_skills`` (see the class docstring note on
        ``_active_skill_registry``) so it survives a sandbox recreation.
        """
        with self._lock:
            self._active_skill_registry[name] = skill_id

    def _forget_active_skill(self, name: str) -> None:
        """Remove *name* from the "previously active" registry (F1).

        Called when a re-activation attempt against a fresh underlying handle
        comes back with ``status="failed"`` — the skill is no longer active
        anywhere, so leaving a phantom "active" entry for it would make a
        future recreation believe it just needs replaying (it doesn't; it
        needs a fresh explicit ``load_skill`` call instead).
        """
        with self._lock:
            self._active_skill_registry.pop(name, None)

    def _snapshot_active_skills(self) -> list[tuple[str, int]]:
        """Return a point-in-time copy of ``(name, skill_id)`` pairs previously activated."""
        with self._lock:
            return list(self._active_skill_registry.items())

    def _record_reactivation_failure(self, name: str, detail: str) -> None:
        with self._lock:
            self.skill_reactivation_errors[name] = detail

    def _clear_reactivation_failure(self, name: str) -> None:
        with self._lock:
            self.skill_reactivation_errors.pop(name, None)

    def get(self) -> Any:
        with self._lock:
            if self._handle is None:
                from services.sandbox_session_service import sandbox_session_service as _sss

                try:
                    self._handle = _sss.get_or_create(
                        self.session_key,
                        self._provider,
                        self.working_dir,
                        conversation=self._conversation,
                        db=self._db,
                        sandbox_service_id=self.sandbox_service_id,
                        owner=self._owner,
                    )
                except Exception:
                    hook = self._on_create_failed
                    if hook is not None:
                        try:
                            hook()
                        except Exception:  # noqa: BLE001
                            pass
                    raise
                if self._provider.requires_file_sync:
                    self._prepare_remote_workspace(_sss)
                # re-activate any skills this proxy previously activated on an
                # earlier (now-replaced) underlying handle — e.g. first materialisation
                # after invalidate() following a SandboxExpiredError mid-conversation, or
                # any other path producing a fresh SandboxHandle/sandbox_id. This must
                # happen before get() returns, so no tool call ever observes a freshly
                # (re)created sandbox with fewer skills active than the conversation had
                # before.
                #
                # Lock-scope note: this runs inside the same `with self._lock:`
                # as the remote-workspace prep above, which already does sandbox I/O
                # under this lock. That's intentional, not an oversight: self._lock is
                # scoped to *this one* _LazySandboxHandle, i.e. one conversation/session
                # (`session_key`) — a different conversation has its own proxy and its
                # own independent RLock, so holding this lock across a (potentially
                # multi-skill, each up to SANDBOX_SKILL_BOOTSTRAP_TIMEOUT_S-long)
                # re-activation loop never serialises *unrelated* turns/conversations.
                # It does serialise concurrent tool calls within THIS conversation behind
                # full recovery, which is the desired behaviour: a tool call must never
                # see a half-recovered sandbox.
                if self._skills_loader is not None:
                    from tools.sandbox.provider import SandboxExpiredError

                    try:
                        self._skills_loader(self._handle)
                    except SandboxExpiredError as exc:
                        # F3b/H1: this can escape the whole re-activation loop when the
                        # lease itself re-raises on eviction, or (H2) when
                        # _reactivate_previous_skills now re-raises after recording the
                        # specific per-skill failure that triggered it. Either way,
                        # `sandbox_session_service` has already dropped the underlying
                        # session by this point, so handing back `self._handle` here
                        # would cache a *confirmed-dead* handle with no self-heal path.
                        # Route through the canonical invalidate() (not a manual
                        # `self._handle = None`) so every related field
                        # (_remote_inputs_prepared, _remote_pre_existing_files) is reset
                        # consistently too — otherwise the next get() would recreate the
                        # sandbox but skip re-pushing input files (early-return in
                        # _prepare_remote_workspace) and misclassify stale pre-existing
                        # files as new outputs. self._lock is an RLock and invalidate()
                        # only re-acquires it, so this reentrant call is safe.
                        #
                        # H2/MEDIUM(b): do NOT set the "*" batch sentinel here — when the
                        # exception originates from _reactivate_previous_skills' per-skill
                        # loop (the common case now that it raises instead of breaking),
                        # a specific per-skill failure was already recorded before the
                        # raise, and overwriting it with a generic "*" would be less
                        # useful, not more. Any exception raised *outside*/*before* the
                        # per-skill loop (e.g. the lease context manager itself) is rare
                        # and still logged below; it doesn't need "*" duplicated either,
                        # since the recreated sandbox will simply appear to have no
                        # skills active, which self-heals on the next load_skill call.
                        logger.error(
                            "sandbox expired while re-activating skills for "
                            "session %s; invalidating so the next get() call recreates "
                            "it cleanly: %s",
                            self.session_key,
                            self._exc_text(exc),
                            exc_info=not self._chat,
                        )
                        self.invalidate()
                        raise
                    except Exception as exc:
                        logger.error(
                            "skills_loader raised while re-activating skills "
                            "for sandbox session %s: %s",
                            self.session_key,
                            self._exc_text(exc),
                            exc_info=not self._chat,
                        )
                        self._record_reactivation_failure("*", str(exc))
            if self._lease_state == "none" and not self._turn_closed and self._handle is not None:
                self._take_turn_lease()
            return self._handle

    def _prepare_remote_workspace(self, sandbox_session_service: Any) -> None:
        if self._remote_inputs_prepared or self._handle is None:
            return
        with sandbox_session_service.use(
            self.session_key,
            conversation=self._conversation,
            db=self._db,
            expected_seconds=30,
            sandbox_service_id=self.sandbox_service_id,
        ):
            _ensure_remote_workspace_layout(self._provider, self._handle)
            try:
                self._remote_pre_existing_files = {
                    _remote_workspace_relative(path)
                    for path in self._provider.list_files(self._handle)
                    if _is_remote_output_file(path)
                }
            except Exception as snap_exc:
                logger.warning(
                    "could not snapshot remote files before turn (%s): %s",
                    self.session_key,
                    self._exc_text(snap_exc),
                )

            for filename, abs_path in self._staged_inputs:
                self._push_input_file(filename, abs_path)

            for pf in self._processed_files:
                filename = _safe_workspace_filename(pf.get("filename", ""))
                file_path = pf.get("file_path")
                if not filename:
                    continue
                try:
                    abs_file_path = _attached_file_path(self._tmp_base, file_path)
                    if abs_file_path and os.path.isfile(abs_file_path):
                        with open(abs_file_path, "rb") as fh:
                            raw = fh.read()
                    else:
                        content = pf.get("content", "")
                        raw = (
                            content.encode("utf-8")
                            if isinstance(content, str)
                            else bytes(content)
                        )
                    remote_input_path = f"{_WORKSPACE_INPUT_DIR}/{filename}"
                    self._provider.write_file(self._handle, remote_input_path, raw)
                    logger.debug("pushed '%s' into sandbox %s", filename, self.session_key)
                except Exception as push_exc:
                    logger.warning(
                        "failed to push file '%s' into sandbox %s: %s",
                        filename,
                        self.session_key,
                        self._exc_text(push_exc),
                    )
        self._remote_inputs_prepared = True

    def _push_input_file(self, filename: str, abs_path: str) -> bool:
        """Write one local file to ``input/<filename>`` in the sandbox. Caller holds a lease. Never raises."""
        try:
            with open(abs_path, "rb") as fh:
                raw = fh.read()
            self._provider.write_file(self._handle, f"{_WORKSPACE_INPUT_DIR}/{filename}", raw)
            logger.debug("pushed staged file '%s' into sandbox %s", filename, self.session_key)
            return True
        except Exception as push_exc:
            logger.warning(
                "failed to push staged file '%s' into sandbox %s: %s",
                filename,
                self.session_key,
                self._exc_text(push_exc),
            )
            return False

    def stage_input_file(self, filename: str, abs_path: str) -> bool:
        """Make a local file available at ``input/<filename>`` in the sandbox, without creating the sandbox.

        Before the sandbox exists the file is only queued, and pushed when code first runs; if the sandbox
        is already prepared it is pushed now. Local (non file-sync) providers read the working dir directly,
        so there is nothing to push. Returns False only when an immediate push failed.
        """
        filename = _safe_workspace_filename(filename)
        with self._lock:
            self._staged_inputs = [(f, p) for f, p in self._staged_inputs if f != filename]
            self._staged_inputs.append((filename, abs_path))
            if not self._provider.requires_file_sync or not self._remote_inputs_prepared or self._handle is None:
                return True
            from services.sandbox_session_service import sandbox_session_service as _sss

            try:
                with _sss.use(
                    self.session_key,
                    conversation=self._conversation,
                    db=self._db,
                    expected_seconds=30,
                    sandbox_service_id=self.sandbox_service_id,
                ):
                    return self._push_input_file(filename, abs_path)
            except Exception as exc:
                logger.warning("could not lease sandbox %s to push '%s': %s", self.session_key, filename, self._exc_text(exc))
                return False

    def __getattr__(self, name: str) -> Any:
        return getattr(self.get(), name)


class _LazySandboxProvider:
    """Provider proxy that materializes the matching lazy handle on use."""

    def __init__(self, provider: Any, lazy_handle: _LazySandboxHandle) -> None:
        self._provider = provider
        self._lazy_handle = lazy_handle
        self.PROVIDER_NAME = getattr(provider, "PROVIDER_NAME", lazy_handle.provider_name)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._provider, name)

    def _resolve(self, handle: Any) -> Any:
        if isinstance(handle, _LazySandboxHandle):
            return handle.get()
        return handle

    def _lease(self, expected_seconds: int = 30):
        if not self._lazy_handle.session_key:
            return nullcontext()
        try:
            from services.sandbox_session_service import sandbox_session_service as _sss

            return _sss.use(
                self._lazy_handle.session_key,
                conversation=self._lazy_handle._conversation,
                db=self._lazy_handle._db,
                expected_seconds=expected_seconds,
                sandbox_service_id=self._lazy_handle.sandbox_service_id,
            )
        except Exception:
            return nullcontext()

    def get_supported_languages(self) -> list[str]:
        return self._provider.get_supported_languages()

    def run_code(self, handle: Any, *args, **kwargs) -> Any:
        resolved = self._resolve(handle)
        with self._lease():
            return self._provider.run_code(resolved, *args, **kwargs)

    def list_files(self, handle: Any, *args, **kwargs) -> Any:
        resolved = self._resolve(handle)
        with self._lease():
            return self._provider.list_files(resolved, *args, **kwargs)

    def read_file(self, handle: Any, *args, **kwargs) -> Any:
        resolved = self._resolve(handle)
        with self._lease():
            return self._provider.read_file(resolved, *args, **kwargs)

    def write_file(self, handle: Any, *args, **kwargs) -> Any:
        resolved = self._resolve(handle)
        with self._lease():
            return self._provider.write_file(resolved, *args, **kwargs)

    def ensure_skill(self, handle: Any, *args, **kwargs) -> Any:
        # H4: ensure_skill must be resolved + leased like the other delegates
        # (it otherwise falls through __getattr__ straight to the raw provider
        # with an unresolved _LazySandboxHandle, which has no .active_skills).
        # Sized to the skill bootstrap timeout (up to 120s by default) plus a
        # margin, not the default ~30s used by the lighter-weight calls above,
        # so the session lease doesn't expire mid-bootstrap.
        resolved = self._resolve(handle)
        expected_seconds = _skill_bootstrap_budget_seconds()
        with self._lease(expected_seconds=expected_seconds):
            result = self._provider.ensure_skill(resolved, *args, **kwargs)
        # record a successful (or degraded-but-still-usable) activation on the
        # long-lived proxy, not just the (recreation-volatile) underlying SandboxHandle —
        # this is what get() replays the next time this session's sandbox is recreated.
        # A "failed" result (e.g. a name collision, OQ-4) is deliberately never recorded.
        #
        # MEDIUM fix: record the (name, skill_id) pair from the *payload the caller
        # passed in* rather than the provider's returned result object. Tenant isolation
        # would otherwise rely on the provider faithfully echoing back the same skill_id
        # it was given — defense-in-depth against a provider bug/compromise silently
        # attributing an activation to the wrong skill. Fall back to the result's own
        # fields only if no payload is identifiable (defensive, should not happen on the
        # documented ensure_skill(handle, payload) call shape).
        if isinstance(handle, _LazySandboxHandle) and getattr(result, "status", None) in ("active", "degraded"):
            payload = args[0] if args else kwargs.get("payload")
            skill_name = getattr(payload, "name", None) or getattr(result, "skill_name", None)
            skill_id = getattr(payload, "skill_id", None)
            if skill_id is None:
                skill_id = getattr(result, "skill_id", None)
            if skill_name and skill_id is not None:
                handle._record_active_skill(skill_name, skill_id)
                # MEDIUM fix: a stale reactivation failure recorded for this exact skill
                # (e.g. by a reactivation loop invoked earlier in the SAME get() call
                # that led to this ensure_skill call) must not survive a subsequent
                # genuine success — otherwise the next load_skill/read_skill_file call
                # for this skill would falsely tell the model to reload an
                # already-working skill.
                handle._clear_reactivation_failure(skill_name)
        return result

    def skills_root(self, handle: Any, *args, **kwargs) -> Any:
        # H-A: same trap as ensure_skill (H4) — this is a hand-maintained
        # delegate list (not a generic __getattr__ rewrite), so any new
        # public SandboxProvider method that takes a handle must get an
        # explicit delegate here too or it silently receives an unresolved
        # _LazySandboxHandle via __getattr__. No lease is taken: the default
        # implementation does no sandbox I/O, it only needs a real
        # SandboxHandle in hand for future per-provider overrides
        # that may branch on handle/metadata.
        resolved = self._resolve(handle)
        return self._provider.skills_root(resolved, *args, **kwargs)


def _skill_bootstrap_budget_seconds() -> int:
    """Return the wall-clock budget (seconds) allotted to a skill bootstrap/re-activation.

    Extracted from ``SANDBOX_SKILL_BOOTSTRAP_TIMEOUT_S`` (default 120s) plus a fixed
    30s margin. MEDIUM fix: this arithmetic previously appeared duplicated in both
    ``_LazySandboxProvider.ensure_skill`` and ``_reactivate_previous_skills`` — both
    now call this single helper instead.
    """
    import config as settings

    return int(getattr(settings, "SANDBOX_SKILL_BOOTSTRAP_TIMEOUT_S", 120)) + 30


def _reactivation_failure_detail(result: Any) -> str:
    """Extract a human-readable failure detail from a ``status="failed"`` result.

    Mirrors ``tools/skill_tools.py``'s ``_activation_failure_response`` phase-picking
    logic (prefer the first ``status="failed"`` phase; fall back to the last phase's
    detail if none is marked failed) so re-activation failures read the same way a
    fresh ``load_skill`` failure would.
    """
    phases = getattr(result, "phases", None) or ()
    failed_phase = next((p for p in phases if getattr(p, "status", None) == "failed"), None)
    if failed_phase is not None:
        return f"{failed_phase.phase}: {failed_phase.detail}"
    last_phase = phases[-1] if phases else None
    if last_phase is not None:
        return f"{last_phase.phase}: {last_phase.detail}"
    return "activation failed (no phase detail available)"


def _reactivate_previous_skills(
    lazy_handle: "_LazySandboxHandle",
    provider: Any,
    payload_provider: Callable[[int], Any],
    real_handle: Any,
) -> None:
    """Re-activate every skill ``lazy_handle`` has ever successfully activated this turn.

    Called from ``_LazySandboxHandle.get()`` right after a *fresh* underlying
    ``SandboxHandle`` is resolved (first materialisation of this proxy, or a
    recreation following ``invalidate()`` — e.g. a ``SandboxExpiredError`` handled
    mid-conversation by ``tools/skill_tools.py``'s ``load_skill``). ``real_handle`` is
    that fresh ``SandboxHandle``; its own ``active_skills`` dict starts empty on every
    recreation, so ``lazy_handle``'s own registry (``_snapshot_active_skills()``,
    which survives recreation *within this turn* — see the scope note on
    ``_active_skill_registry``) is the source of truth for what needs replaying.

    ``ensure_skill`` communicates failure through its **return value**
    (``status: "active"|"degraded"|"failed"``), never by raising (only
    ``SandboxExpiredError`` raises) — so every call here is branched explicitly on
    ``result.status`` (F1): only ``"active"``/``"degraded"`` clears a prior failure;
    ``"failed"`` (or any other unexpected status) is recorded as a failure AND the
    skill is dropped from the registry — it is no longer active anywhere, so leaving a
    phantom "active" entry would make the *next* recreation believe it just needs
    replaying instead of a fresh ``load_skill`` call.

    A ``SandboxExpiredError`` for one skill means the sandbox itself is confirmed dead
    (F3a): the loop aborts immediately rather than burning a full upload+bootstrap
    timeout per remaining skill against a sandbox already known to be gone.

    The whole loop is bounded by a single wall-clock budget (not multiplied by skill
    count) — any skills not reached before the deadline are recorded as
    not-yet-replayed rather than attempted; they self-heal on the next explicit
    ``load_skill`` call for that skill, which is already idempotent.
    """
    # MEDIUM fix: clear the batch-level "*" sentinel before the early-return below too,
    # not just later on — a stale "*" from an earlier cycle (e.g. a lease-context
    # failure with no skills to replay this time) must not linger and be misread as
    # applying to this call.
    lazy_handle._clear_reactivation_failure("*")

    previously_active = lazy_handle._snapshot_active_skills()
    if not previously_active:
        return

    budget_seconds = _skill_bootstrap_budget_seconds()
    deadline = monotonic() + budget_seconds

    lease_ctx: Any = nullcontext()
    if lazy_handle.session_key:
        try:
            from services.sandbox_session_service import sandbox_session_service as _sss

            lease_ctx = _sss.use(
                lazy_handle.session_key,
                conversation=lazy_handle._conversation,
                db=lazy_handle._db,
                expected_seconds=budget_seconds,
                sandbox_service_id=lazy_handle.sandbox_service_id,
            )
        except Exception:
            lease_ctx = nullcontext()

    from tools.sandbox.provider import SandboxExpiredError

    with lease_ctx:
        for idx, (name, skill_id) in enumerate(previously_active):
            if monotonic() > deadline:
                detail = (
                    "not attempted: re-activation wall-clock budget exceeded; will be "
                    "replayed lazily on the next load_skill call"
                )
                logger.warning(
                    "re-activation budget exceeded for session %s — skipping "
                    "%d remaining skill(s) starting with '%s'",
                    lazy_handle.session_key,
                    len(previously_active) - idx,
                    name,
                )
                for remaining_name, _remaining_id in previously_active[idx:]:
                    lazy_handle._record_reactivation_failure(remaining_name, detail)
                break

            try:
                payload = payload_provider(skill_id)
                result = provider.ensure_skill(real_handle, payload)
            except SandboxExpiredError as exc:
                # F3a/H2: the sandbox is confirmed dead — every remaining skill would
                # fail the exact same way, each burning a full timeout pointlessly.
                # Record this one, then RE-RAISE (not `break`) so the exception
                # propagates all the way to get()'s own SandboxExpiredError handling
                # (F3b/H1), which is the only place that actually invalidates the
                # cached handle. Swallowing it here (as the previous round's `break`
                # did) would let get() return/cache a handle already proven dead, with
                # no guaranteed self-heal trigger on every code path.
                logger.error(
                    "sandbox expired while re-activating skill '%s' (id=%s) "
                    "for session %s — aborting remaining re-activations: %s",
                    name,
                    skill_id,
                    lazy_handle.session_key,
                    exc,
                    exc_info=True,
                )
                lazy_handle._record_reactivation_failure(name, str(exc))
                raise
            except Exception as exc:
                logger.error(
                    "failed to re-activate skill '%s' (id=%s) after sandbox "
                    "recreation for session %s: %s",
                    name,
                    skill_id,
                    lazy_handle.session_key,
                    exc,
                    exc_info=True,
                )
                lazy_handle._record_reactivation_failure(name, str(exc))
                continue

            status = getattr(result, "status", None)
            if status in ("active", "degraded"):
                lazy_handle._clear_reactivation_failure(name)
            else:
                # status == "failed" (or an unrecognised/malformed status — treated the
                # same, conservatively, as a failure) — F1: never inferred as success
                # from the mere absence of a raised exception.
                detail = _reactivation_failure_detail(result) if status == "failed" else (
                    f"unexpected activation status: {status!r}"
                )
                logger.error(
                    "re-activation of skill '%s' (id=%s) for session %s "
                    "reported status=%r — %s",
                    name,
                    skill_id,
                    lazy_handle.session_key,
                    status,
                    detail,
                )
                lazy_handle._record_reactivation_failure(name, detail)
                lazy_handle._forget_active_skill(name)


def _sandbox_owner(user_context: Optional[Dict], turn_config: Any = None) -> tuple | None:
    """``(app_id, user_id | None)`` of a CHAT sandbox session, for the per-user / per-App limits.

    Only the App Chat is limited per owner. Agents (playground, public API, MCP, A2A, sub-agents, scheduled tasks)
    keep exactly their previous capacity behaviour: only the global cap applies (``None`` = not limited).
    """
    if turn_config is None or not isinstance(getattr(turn_config, "app_id", None), int):
        return None
    user_id = (user_context or {}).get("user_id")
    return (turn_config.app_id, user_id if isinstance(user_id, int) and not isinstance(user_id, bool) else None)


def _safe_workspace_filename(filename: str) -> str:
    """Return a filename safe for one workspace directory level."""
    return os.path.basename((filename or "").replace("\\", "/")).replace("/", "_")


def _workspace_layout_paths(working_dir: str) -> dict[str, str]:
    return {
        "input": os.path.join(working_dir, _WORKSPACE_INPUT_DIR),
        "work": os.path.join(working_dir, _WORKSPACE_WORK_DIR),
        "output": os.path.join(working_dir, _WORKSPACE_OUTPUT_DIR),
    }


def _workspace_dir(tmp_base: str, *parts: str) -> str:
    """Directory under ``tmp_base`` for a turn's workspace.

    ``parts`` include caller identity (user/app/conversation ids), so the normalised path
    must stay inside ``tmp_base``; anything else is rejected instead of being created.
    """
    base = os.path.normpath(tmp_base)
    path = os.path.normpath(os.path.join(base, *parts))
    if not path.startswith(base + os.sep):
        raise HTTPException(status_code=400, detail="Invalid workspace path")
    return path


def _attached_file_path(tmp_base: str, file_path: Optional[str]) -> Optional[str]:
    """Absolute path of an attached file, or None if it has none or it is not under ``tmp_base``."""
    if not file_path:
        return None
    try:
        return resolve_within(tmp_base, file_path)
    except UnsafePathError:
        logger.warning("An attached file is not under the temporary folder; its path is ignored")
        return None


def _ensure_local_workspace_layout(working_dir: str) -> dict[str, str]:
    paths = _workspace_layout_paths(working_dir)
    os.makedirs(working_dir, exist_ok=True)
    for path in paths.values():
        os.makedirs(path, exist_ok=True)
    return paths


def _remote_workspace_relative(path: str) -> str:
    """Normalize provider list_files output to a workspace-relative path."""
    normalized = posixpath.normpath(str(path or "").replace("\\", "/"))
    for prefix in _REMOTE_WORKSPACE_PREFIXES:
        if normalized.startswith(prefix):
            normalized = normalized[len(prefix):]
            break
    return normalized.lstrip("/")


def _is_remote_output_file(path: str) -> bool:
    rel = _remote_workspace_relative(path)
    if rel in ("", ".", _WORKSPACE_OUTPUT_DIR):
        return False
    if not rel.startswith(f"{_WORKSPACE_OUTPUT_DIR}/"):
        return False
    parts = rel.split("/")
    return all(part and not part.startswith(".") and part not in ("..",) for part in parts)


def _ensure_remote_workspace_layout(provider: Any, handle: Any) -> None:
    """Best-effort creation of input/work/output inside the sandbox workspace."""
    try:
        languages = set(provider.get_supported_languages())
    except Exception:
        languages = set()
    try:
        if "bash" in languages:
            provider.run_code(
                handle,
                f"mkdir -p {_WORKSPACE_INPUT_DIR} {_WORKSPACE_WORK_DIR} {_WORKSPACE_OUTPUT_DIR}",
                language="bash",
                timeout=10,
            )
        elif "python" in languages:
            provider.run_code(
                handle,
                (
                    "import os\n"
                    f"for p in {[_WORKSPACE_INPUT_DIR, _WORKSPACE_WORK_DIR, _WORKSPACE_OUTPUT_DIR]!r}:\n"
                    "    os.makedirs(p, exist_ok=True)\n"
                ),
                language="python",
                timeout=10,
            )
    except Exception as exc:
        logger.debug("Could not create remote workspace layout: %s", exc, exc_info=True)


# Max time the chat completion hook may run (must stay below the streaming finalize grace).
HOOK_TIMEOUT_S = 10.0


def last_ai_message_id(state: Any, *, current_turn_only: bool = False) -> Optional[str]:
    """Id of the message that is the turn's final answer, from a graph state/result dict.

    The one place deciding which message is "final" (sync, streaming run-local capture and the
    streaming checkpoint fallback all use it). Preference: the last AIMessage that has content and
    no pending ``tool_calls``. If there is none (the turn ended on tool calls/tool messages, or
    the answer is only a ``structured_response``) it falls back to the last AIMessage that has an
    id, and returns None when no AIMessage has one. ``structured_response`` itself has no id.

    ``current_turn_only`` (full thread states/results): only messages after the last HumanMessage
    are considered, so an empty final message can never resolve to an answer of an earlier turn.
    """
    messages = state.get("messages") if isinstance(state, dict) else None
    if current_turn_only and messages:
        for index in range(len(messages) - 1, -1, -1):
            if getattr(messages[index], "type", None) == "human":
                messages = messages[index + 1:]
                break
    ai_messages = [m for m in (messages or []) if getattr(m, "type", None) == "ai"]
    for msg in reversed(ai_messages):
        if getattr(msg, "content", None) and not getattr(msg, "tool_calls", None) and getattr(msg, "id", None):
            return str(msg.id)
    for msg in reversed(ai_messages):
        if getattr(msg, "id", None):
            return str(msg.id)
    return None


# Output deliveries of paused turns still running, by conversation id (per process). A disconnected client does not
# stop one, and the conversation's next turn waits for it before listing what is already in output/.
_pause_deliveries: Dict[int, "asyncio.Task"] = {}
PAUSE_RESPONSE_WAIT_S = 5.0  # how long a paused response waits for its files before saying they are pending
PAUSE_DELIVERY_MARGIN_S = 10.0  # on top of the pull budget (slot wait included): registering the files
PAUSE_DELIVERY_MAX_WAIT_S = 60.0  # when the pull has no time budget
# Whatever the pull budget: uvicorn (20 s) and the A2A runtime (10 s) already use most of the 45 s stop grace period.
SHUTDOWN_DELIVERY_WAIT_S = 10.0


@dataclass(frozen=True)
class PauseDelivery:
    """What the delivery at an approval pause gave by the time the response is built."""

    files_data: tuple = ()
    skipped: int = 0  # files that could not be delivered (limits / time / errors)
    pending: bool = False  # still running: the files appear in the conversation shortly

    def response_extras(self) -> Dict[str, Any]:
        """Optional keys of a paused response (metadata / ``done`` data), only when they say something."""
        return {
            **({"outputs_skipped": self.skipped} if self.skipped else {}),
            **({"files_pending": True} if self.pending else {}),
        }


def _delivery_wait_s() -> float:
    """Longest a delivery can reasonably take: the next turn waits no longer than this."""
    from services.sandbox_output_pull import PullLimits

    budget = PullLimits.from_settings().time_budget_s
    return budget + PAUSE_DELIVERY_MARGIN_S if budget else PAUSE_DELIVERY_MAX_WAIT_S


def _running_pause_delivery(conversation_id: Optional[int]) -> Optional["asyncio.Task"]:
    task = _pause_deliveries.get(conversation_id)
    if task is None or task.done() or task.get_loop() is not asyncio.get_running_loop():
        return None
    return task


async def _wait_for_pause_delivery(conversation_id: Optional[int], db: Optional[Session] = None) -> None:
    """Wait for the conversation's running delivery, if any, without holding a database transaction."""
    task = _running_pause_delivery(conversation_id)
    if task is None:
        return
    if db is not None:
        db.commit()
    done, _ = await asyncio.wait({task}, timeout=_delivery_wait_s())  # never cancels the delivery
    if not done:
        logger.warning("Outputs of a paused turn are still being delivered (conversation %s)", conversation_id)


async def wait_for_pause_deliveries() -> None:
    """Shutdown: give the running deliveries a short, fixed time."""
    loop = asyncio.get_running_loop()
    tasks = {task for task in _pause_deliveries.values() if not task.done() and task.get_loop() is loop}
    if tasks:
        _, unfinished = await asyncio.wait(tasks, timeout=SHUTDOWN_DELIVERY_WAIT_S)
        if unfinished:
            logger.warning("Shutting down with %d output deliveries unfinished", len(unfinished))


def _is_conversation_free(db: Session, conversation_id: int) -> bool:
    try:
        approvals.check_conversation_free(db, conversation_id)
    except approvals.ApprovalPendingError:
        return False
    return True


def _end_transaction(db: Session) -> None:
    """Release the connection before waiting on something slow; never raises."""
    try:
        db.commit()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not end the transaction of a paused turn (%s)", type(exc).__name__)
        db.rollback()


def _files_data(refs: list) -> List[Dict[str, Any]]:
    return [{"file_id": f.file_id, "filename": f.filename, "file_type": f.file_type} for f in refs]


def _quota_user_id(user_context: Optional[Dict]) -> Any:
    """User charged for system-LLM usage: scheduled tasks bill their creator (billing_user_id)."""
    if not user_context:
        return None
    return user_context.get('billing_user_id') or user_context.get('user_id')


def _inject_file_markers(text: str, files: list) -> str:
    """Replace [Image saved: x] placeholders with file:// markdown markers.

    Files whose placeholder is not found in the text are appended at the end.
    Images become standard markdown images; other files become download links.
    """
    if not isinstance(text, str):
        return text

    remaining = []
    for f in files:
        if f.file_type in _IMAGE_FILE_TYPES:
            marker = f"![{f.filename}](file://{f.file_id})"
        else:
            marker = f"[📎 {f.filename}](file://{f.file_id})"

        placeholder = f"[Image saved: {f.filename}]"
        if placeholder in text:
            text = text.replace(placeholder, marker)
        else:
            remaining.append(marker)

    if remaining:
        text = text.rstrip() + "\n\n" + "\n\n".join(remaining)

    return text


def pii_blocked_message(exc) -> str:
    """User-facing text for a PII middleware configured to block (never echoes the data)."""
    kind = str(getattr(exc, "pii_type", "personal data")).replace("_", " ")
    return f"The message was blocked because it contains personal data ({kind})."


def _may_be_paused(ctx: AgentExecutionContext) -> bool:
    """Only conversations of agents with human approval can be waiting for one."""
    from tools.middleware.factory import human_in_the_loop_config

    if is_chat_turn(ctx):
        # create_agent ignores the agent's middlewares for a chat turn: nothing can be paused.
        return False
    return ctx.conversation is not None and human_in_the_loop_config(ctx.fresh_agent) is not None


class RunPausedForApproval(Exception):
    """The run stopped at a human-in-the-loop interrupt; carries what is needed to record it."""

    def __init__(self, agent_chain: Any, config: Dict[str, Any]) -> None:
        super().__init__("Agent run paused for human approval")
        self.agent_chain = agent_chain
        self.config = config


def approval_http_exception(exc) -> HTTPException:
    """Map an ApprovalError to an HTTP error with a stable machine-readable code."""
    return HTTPException(status_code=exc.status_code, detail=exc.to_dict())


@dataclass(frozen=True)
class GraphResume:
    """Answer to a paused approval: the ``Command`` to send and the interrupt it must answer."""

    command: Any
    interrupt_id: str

    @classmethod
    def for_approval(
        cls, approval: Optional[HITLApproval], decisions: Optional[List[Dict[str, Any]]]
    ) -> "GraphResume | None":
        if approval is None:
            return None
        from langgraph.types import Command
        return cls(Command(resume={"decisions": decisions}), approval.interrupt_id)


class AgentExecutionService:
    """Unified service for agent execution - used by both public and internal APIs"""
    
    # Shared thread pool for blocking I/O operations (file processing, OCR, etc.)
    _executor = ThreadPoolExecutor(max_workers=10, thread_name_prefix="agent_exec")
    
    def __init__(self):
        self.agent_service = AgentService()
        self.session_service = SessionManagementService()
        self.agent_execution_repo = AgentExecutionRepository()
    
    async def execute_agent_chat_with_file_refs(
        self,
        agent_id: int,
        message: str,
        file_references: List = None,
        search_params: Dict = None,
        user_context: Dict = None,
        conversation_id: int = None,
        db: Session = None,
        channel: ApprovalChannel = ApprovalChannel.INTERNAL_SYNC,
        resume_approval: Optional[HITLApproval] = None,
        resume_decisions: Optional[List[Dict[str, Any]]] = None,
        turn_config: Optional["ResolvedChatConfig"] = None,
        on_turn_completed: Optional[TurnCompletedHook] = None,
    ) -> Dict[str, Any]:
        """Execute agent chat with persistent file references.

        With ``resume_approval`` + ``resume_decisions`` the turn answers that approval
        (already claimed by the caller) instead of sending ``message``.

        When the run pauses for human approval, interactive channels get
        ``status="requires_approval"`` and the recorded approval; other channels reject
        the pause on the spot (so the conversation is not left paused) and get an
        ``ApprovalNotSupportedError`` as HTTP 409.

        ``turn_config`` (flexible App chat only) is the frozen per-request configuration; it makes
        the turn run on the hidden internal chat agent with the turn's own model/silo/skills/MCP
        and requires ``conversation_id``. ``on_turn_completed`` is an async hook
        ``(TurnCompleted) -> dict | None`` called once the turn completed (see
        :meth:`_finalize_turn`). Neither can be combined with a resume. Without ``turn_config``
        nothing changes.

        Returns:
            Dict containing agent response and metadata (chat turns also carry
            ``assistant_message_id``).
        """
        if turn_config is not None and (resume_approval is not None or resume_decisions is not None):
            # Programming error: resume paths never carry a turn config (chat turns cannot pause).
            raise ValueError("turn_config cannot be combined with an approval resume")
        if turn_config is not None and channel != ApprovalChannel.INTERNAL_CHAT:
            raise ValueError("a chat turn must use ApprovalChannel.INTERNAL_CHAT")
        # Set + reset (no yield here): a nested run (agent-as-tool) must not overwrite the outer context.
        with service_call_context(**agent_turn_context_kwargs(channel, user_context, agent_id)):
            return await self._execute_agent_chat_with_file_refs_impl(
                agent_id, message, file_references, search_params, user_context, conversation_id,
                db, channel, resume_approval, resume_decisions, turn_config, on_turn_completed,
            )

    async def _execute_agent_chat_with_file_refs_impl(
        self,
        agent_id: int,
        message: str,
        file_references: List = None,
        search_params: Dict = None,
        user_context: Dict = None,
        conversation_id: int = None,
        db: Session = None,
        channel: ApprovalChannel = ApprovalChannel.INTERNAL_SYNC,
        resume_approval: Optional[HITLApproval] = None,
        resume_decisions: Optional[List[Dict[str, Any]]] = None,
        turn_config: Optional["ResolvedChatConfig"] = None,
        on_turn_completed: Optional[TurnCompletedHook] = None,
    ) -> Dict[str, Any]:
        """Body of :meth:`execute_agent_chat_with_file_refs` (runs inside the call context)."""
        ctx = None
        sandbox_turn_active = False
        try:
            ctx = await self._prepare_turn(
                agent_id=agent_id,
                message=message,
                file_references=file_references,
                search_params=search_params,
                user_context=user_context,
                conversation_id=conversation_id,
                db=db,
                turn_config=turn_config,
                resuming=resume_approval is not None,
            )
            if resume_approval is None and _may_be_paused(ctx) and db is not None:
                expired = approvals.check_conversation_free(db, ctx.conversation.conversation_id)
                if expired is not None:
                    await self.expire_approval(db, expired.id)
            sandbox_turn_active = self._begin_sandbox_turn(ctx, db=db)

            # Release the sync connection to the pool during the LLM call; the
            # agent chain uses the async checkpointer, not this session. ctx
            # objects expire but stay attached for _finalize_turn to reload.
            if db is not None:
                db.commit()

            temp_silo_ids = self._resolve_temp_silo_ids(ctx, agent_id, db)
            turn_outcome = TurnOutcome()
            try:
                response = await self._execute_agent_async(
                    ctx.fresh_agent,
                    ctx.enhanced_message,
                    ctx.search_params,
                    ctx.session_id_for_cache,
                    ctx.user_context,
                    ctx.image_files,
                    processed_files=ctx.processed_files,
                    working_dir=ctx.working_dir,
                    sandbox_handle=ctx.sandbox_handle,
                    sandbox_provider=ctx.sandbox_provider,
                    sandbox_session_key=ctx.sandbox_session_key,
                    temp_silo_ids=temp_silo_ids or None,
                    resume=GraphResume.for_approval(resume_approval, resume_decisions),
                    turn_config=ctx.turn_config,
                    turn_outcome=turn_outcome,
                    conversation_id=ctx.effective_conv_id,
                )
            except RunPausedForApproval as paused:
                return await self._handle_pause(ctx, paused, db, channel)

            result = await self._finalize_turn(
                ctx, response, db,
                assistant_message_id=turn_outcome.assistant_message_id,
                on_turn_completed=on_turn_completed,
                execution_event_id=turn_outcome.execution_event_id,
            )
            result["status"] = "completed"
            return result

        except approvals.ApprovalError as exc:
            raise approval_http_exception(exc) from exc
        except HTTPException:
            raise
        except ServiceRetiredError:
            # Already logged once by ensure_service_active; mapped to 409 at the edge.
            raise
        except InternalChatSessionError as e:
            # Caller/invariant bug (chat turn without a conversation session): fail the turn,
            # never fall back to a shared thread.
            logger.error("Internal chat turn has no conversation session: %s", e, exc_info=True)
            raise HTTPException(status_code=500, detail="Chat session is not available")
        except Exception as e:
            if isinstance(e, ChatConversationBusyError):
                raise  # the busy marker was lost: mapped to 409 CONVERSATION_BUSY (+ Retry-After) at the edge
            if turn_config is not None and ctx is not None and isinstance(e, GraphRecursionError):
                # Out of graph steps: not a failure of the conversation. Keep it (and its checkpoint / sandbox),
                # save what the sandbox already produced and answer with a stable, translatable error.
                await self.handle_chat_step_limit(ctx, e)
                raise ChatStepLimitError() from e
            log_turn_failure(
                logger, "Error executing agent chat", e, chat_turn=turn_config is not None,
                agent_id=agent_id, conversation_id=ctx.effective_conv_id if ctx is not None else conversation_id,
            )
            if turn_config is not None:
                # The text can echo MCP URLs or provider bodies; it stays in the server log.
                raise HTTPException(status_code=500, detail="Agent execution failed")
            raise HTTPException(status_code=500, detail=f"Agent execution failed: {str(e)}")
        finally:
            if ctx is not None:
                if sandbox_turn_active:
                    self._end_sandbox_turn(ctx, db=db)
                self._release_turn_lease(ctx)

    @staticmethod
    def _resolve_temp_silo_ids(ctx, agent_id: int, db: Optional[Session]) -> Optional[List[int]]:
        """Temporary playground media/file silos of this conversation's session."""
        session_id_for_media = ctx.conversation.session_id if ctx.conversation else None
        app_id = ctx.user_context.get("app_id") if ctx.user_context else None
        if not (session_id_for_media and db and app_id):
            return None
        try:
            from services.playground_media_service import PlaygroundMediaService
            return PlaygroundMediaService.get_temp_silo_ids_for_agent(app_id, agent_id, session_id_for_media, db)
        except Exception as e:
            logger.warning(f"Could not resolve temp silos: {e}")
            return None

    # ------------------------------------------------------------------
    # Human-in-the-loop approvals
    # ------------------------------------------------------------------

    async def resume_approval(
        self,
        db: Session,
        resume: "approvals.ResumeRequest",
        user_context: Dict[str, Any],
        channel: ApprovalChannel,
    ) -> Dict[str, Any]:
        """Run the rest of a turn for a claimed approval and record its outcome."""
        agent_id, conversation_id = resume.approval.agent_id, resume.approval.conversation_id
        try:
            result = await self._run_approved_turn(db, resume, user_context, channel)
        finally:
            await approvals.drop_held_uploads(db, agent_id, conversation_id)
        return result

    async def _run_approved_turn(
        self,
        db: Session,
        resume: "approvals.ResumeRequest",
        user_context: Dict[str, Any],
        channel: ApprovalChannel,
    ) -> Dict[str, Any]:
        approval_id = resume.approval.id
        try:
            result = await self.execute_agent_chat_with_file_refs(
                agent_id=resume.approval.agent_id,
                message="",
                user_context=user_context,
                conversation_id=resume.approval.conversation_id,
                db=db,
                channel=channel,
                resume_approval=resume.approval,
                resume_decisions=resume.decisions,
            )
        except HTTPException as exc:
            code = exc.detail.get("code") if isinstance(exc.detail, dict) else None
            if code == approvals.ApprovalStaleError.code:
                approvals.finish(db, approval_id, ApprovalStatus.CANCELLED, reason="stale")
            elif code == approvals.ApprovalNotSupportedError.code:
                # Resumed fine, then paused again where nobody can answer (already rejected).
                approvals.finish(
                    db, approval_id, resume.final_status,
                    reason=resume.reason, decisions=resume.decisions, decided_by=resume.decided_by,
                )
            elif finish_if_agent_unavailable(db, approval_id, exc):
                pass
            else:
                # Still answerable if the run failed before consuming the pause; a pause that
                # was consumed is detected as stale on the next attempt.
                approvals.release(db, approval_id, f"{exc.status_code}: {exc.detail}")
            raise
        approvals.finish(
            db, approval_id, resume.final_status,
            reason=resume.reason, decisions=resume.decisions, decided_by=resume.decided_by,
        )
        return result

    async def expire_approval(self, db: Session, approval_id: str) -> bool:
        """Resolve an expired approval as rejected. False if it was not (or no longer) expirable."""
        if not approvals.claim_for_expiry(db, approval_id):
            return False
        approval = HITLApprovalRepository.get(db, approval_id)
        resume = approvals.ResumeRequest(
            approval, approvals.reject_all(approval, approvals.EXPIRED_MESSAGE), ApprovalStatus.EXPIRED,
            reason="timeout",
        )
        try:
            await self.resume_approval(
                db, resume, approvals.system_user_context(approval), ApprovalChannel.INTERNAL_SYNC
            )
        except HTTPException as exc:
            # The agent asked for another approval after the rejection; that one was rejected too.
            if not (isinstance(exc.detail, dict) and exc.detail.get("code") == approvals.ApprovalNotSupportedError.code):
                raise
        return True

    async def _handle_pause(
        self, ctx: AgentExecutionContext, paused: RunPausedForApproval, db: Session, channel: ApprovalChannel,
    ) -> Dict[str, Any]:
        """Record the pause; return it to interactive callers, reject it for everyone else."""
        from tools.middleware.factory import human_in_the_loop_config

        requester = approvals.Requester.from_user_context(ctx.user_context)
        conversation_id = ctx.conversation.conversation_id if ctx.conversation else None
        if conversation_id is None or db is None:
            raise HTTPException(status_code=500, detail="Agent execution failed")
        answerable = not is_chat_turn(ctx) and approvals.is_interactive(channel) and (
            requester.user_id is not None or requester.api_key_hash
        )
        approval = await approvals.open_approval(
            db,
            agent_chain=paused.agent_chain,
            config=paused.config,
            conversation_id=conversation_id,
            agent_id=ctx.agent_id,
            app_id=ctx.fresh_agent.app_id,
            channel=channel,
            requester=requester,
            hitl_config=human_in_the_loop_config(ctx.fresh_agent),
            answerable=bool(answerable),
        )
        if approval is None:
            raise HTTPException(status_code=500, detail="Agent execution failed")

        if answerable:
            # Everything that reads the database comes first: no transaction stays open during the delivery.
            response = {
                "status": "requires_approval",
                "response": "",
                "agent_id": ctx.agent_id,
                "conversation_id": conversation_id,
                "metadata": {
                    "agent_name": ctx.agent.name,
                    "agent_type": ctx.agent.type,
                    "files_processed": len(ctx.processed_files),
                    "has_memory": ctx.agent.has_memory,
                },
                "pending_approval": approvals.pending_schema(approval),
                "parsed_response": "",
                "effective_conv_id": ctx.effective_conv_id,
            }
            _end_transaction(db)
            # After the approval is recorded, so a slow, failing or interrupted delivery cannot lose the pause,
            # and before the uploads are copied, so a request cancelled during the copy does not lose it either.
            delivering = self._start_pause_delivery(ctx)
            await self._keep_uploads_for_approval(ctx, db)
            delivery = await self._await_pause_delivery(delivering)
            response["metadata"].update(delivery.response_extras())
            response["files_data"] = list(delivery.files_data)
            return response

        cancelled = False
        try:
            await self._reject_in_place(paused, approval, db)
        except asyncio.CancelledError:
            cancelled = True
            raise
        except Exception:
            db.rollback()  # the commit below must not persist anything half-written
            raise
        finally:
            # After the rejection: the agent may have run more code while answering it.
            if cancelled:
                self._start_pause_delivery(ctx)
            else:
                _end_transaction(db)
                await self._deliver_pause_outputs(ctx)
        tools = ", ".join(a["name"] for a in approval.actions)
        raise approvals.ApprovalNotSupportedError(
            f"This agent needs human approval before running {tools}, which this channel cannot provide. "
            "The tool was not executed.",
            approval_id=approval.id,
        )

    async def _keep_uploads_for_approval(self, ctx: AgentExecutionContext, db: Session) -> None:
        """Keep this turn's uploads for the resumed turn, if the agent could save them then. Never raises.

        The upload of a first message without ``conversation_id`` is removed when its request ends. The copy runs
        off the event loop; a cancelled request, however many times it is cancelled, waits for it, so that the
        sources are not removed under it.
        """
        try:
            uploads = [f for f in ctx.processed_files if f.get("uploaded_this_turn")]
            if not uploads:
                return
            can_save = bool(RepositoryRepository.get_save_targets(db, ctx.agent_id))
            _end_transaction(db)  # no connection is held during the copy, or the delivery that follows
            if not can_save:
                return
            copying = asyncio.ensure_future(asyncio.to_thread(
                FileManagementService().hold_uploads,
                ctx.agent_id, ctx.user_context, ctx.effective_conv_id, uploads,
            ))
            cancelled = None
            # The scope holds back anyio's repeated cancellation (a client gone); the loop holds back ``cancel()``.
            with anyio.CancelScope(shield=True):
                while not copying.done():
                    try:
                        await asyncio.wait([copying])  # never cancels the copy
                    except asyncio.CancelledError as exc:
                        cancelled = exc
            if cancelled is not None:
                raise cancelled
            copying.result()
        except Exception as exc:  # noqa: BLE001 - the pause must still be answered
            logger.warning("Could not keep the uploads of a paused turn (%s)", type(exc).__name__)

    async def _reject_in_place(self, paused: RunPausedForApproval, approval: HITLApproval, db: Session) -> None:
        """Reject a pause nobody can answer so the conversation is not left paused."""
        from langgraph.types import Command

        config = {**paused.config, "configurable": dict(paused.config.get("configurable", {}))}
        config["configurable"].pop("checkpoint_id", None)
        decisions = approvals.reject_all(approval, approvals.NOT_INTERACTIVE_MESSAGE)
        approval_id = approval.id
        final_decisions = approvals.reject_all(approval, approvals.NOT_INTERACTIVE_MESSAGE)  # read before any rollback
        failed = True
        try:
            async with asyncio.timeout(AGENT_RUN_TIMEOUT_SECONDS):
                # The agent may ask for another approved tool after a rejection; bound the loop.
                for _ in range(3):
                    await paused.agent_chain.ainvoke(Command(resume={"decisions": decisions}), config=config)
                    pause = await approvals.read_pause(paused.agent_chain, config)
                    if pause is None:
                        break
                    decisions = [
                        {"type": "reject", "message": approvals.NOT_INTERACTIVE_MESSAGE}
                        for _ in pause.action_requests
                    ]
            failed = False
        finally:
            # Always end CANCELLED/channel_not_interactive, also when the resume raised or was cancelled:
            # a row left DECIDING would be re-pended by the expiry sweeper while the thread is still paused.
            try:
                if failed:
                    await self._close_unanswered_tool_calls(
                        paused.agent_chain, config, gated_ids={a.get("action_id") for a in (approval.actions or [])},
                    )
                    db.rollback()  # the failed resume may have left the session in an aborted transaction
                    from repositories.internal_chat_repository import set_local_timeouts
                    from services.internal_chat.chat_service import HOOK_LOCK_TIMEOUT_MS, HOOK_STATEMENT_TIMEOUT_MS

                    # Bounds lock waits and statement time once connected (ended by finish's commit); it does not
                    # bound connecting to an unreachable DB.
                    set_local_timeouts(db, HOOK_LOCK_TIMEOUT_MS, HOOK_STATEMENT_TIMEOUT_MS)
                approvals.finish(
                    db, approval_id, ApprovalStatus.CANCELLED, reason="channel_not_interactive",
                    decisions=final_decisions,
                )
            except Exception as close_exc:
                if not failed:
                    raise
                # Never mask the original error; the sweeper recovers a stuck row.
                logger.error(
                    "Could not close the rejected approval %s (%s)", approval_id, type(close_exc).__name__
                )
                try:
                    db.rollback()  # do not leave an open/aborted transaction carrying the local timeouts
                except Exception:  # noqa: BLE001
                    pass

    @staticmethod
    async def _close_unanswered_tool_calls(
        agent_chain: Any, config: Dict[str, Any], gated_ids: Optional[set] = None
    ) -> None:
        """Best effort: answer the thread's unanswered tool calls.

        Calls of the approval's gated actions (``gated_ids``) get the rejection text; any other unanswered call
        (an ungated tool that may have started) gets a neutral "did not complete" text, never a claim it did not run.

        When the rejection resume fails before the rejection is recorded, the thread keeps an AI message whose
        tool calls have no tool message; providers other than OpenAI would then fail every later turn. Bounded,
        never raises (the caller is propagating the original error).
        """
        from langchain_core.messages import ToolMessage

        try:
            async with asyncio.timeout(10):
                state = await agent_chain.aget_state(config)
                messages = list((getattr(state, "values", None) or {}).get("messages", []))
                last_ai_index = next(
                    (i for i in range(len(messages) - 1, -1, -1) if getattr(messages[i], "type", None) == "ai"), None
                )
                if last_ai_index is None:
                    return
                answered = {
                    getattr(m, "tool_call_id", None) for m in messages[last_ai_index + 1:]
                    if getattr(m, "type", None) == "tool"
                }
                missing = [
                    call for call in (getattr(messages[last_ai_index], "tool_calls", None) or [])
                    if call.get("id") not in answered
                ]
                if not missing:
                    return
                await agent_chain.aupdate_state(
                    config,
                    {"messages": [
                        ToolMessage(
                            content=(
                                approvals.NOT_INTERACTIVE_MESSAGE if call["id"] in (gated_ids or ())
                                else "The tool call did not complete."
                            ),
                            tool_call_id=call["id"], name=call.get("name"), status="error",
                        )
                        for call in missing
                    ]},
                )
        except BaseException as exc:  # noqa: BLE001 - includes the timeout; the original error must propagate
            logger.warning("Could not close the unanswered tool calls of a rejected pause (%s)", type(exc).__name__)

    async def _prepare_turn(
        self,
        agent_id: int,
        message: str,
        file_references: List = None,
        search_params: Dict = None,
        user_context: Dict = None,
        conversation_id: int = None,
        db: Session = None,
        turn_config: Optional["ResolvedChatConfig"] = None,
        resuming: bool = False,
    ) -> AgentExecutionContext:
        """Run all setup steps for one agent chat turn.

        Validates access, resolves the conversation / session, builds the
        enhanced message, and resolves the working directory.  Does NOT invoke
        the LangGraph chain — that is the caller's responsibility.

        Execution choke point for the hidden internal chat agent: every channel passes through
        here, so the agent is loaded with ``include_internal=True`` and then rejected (same 404 as
        a missing agent) unless the turn carries a ``turn_config`` (only the Chat does), and a
        ``turn_config`` on a standard agent is rejected too. A ``turn_config`` without
        ``conversation_id`` is a 400 (the Chat never auto-creates conversations here).

        With ``turn_config`` the checkpointer thread's session id is the conversation's own
        ``session_id`` (deterministic, DB-backed) — never the in-memory
        ``SessionManagementService`` lookup, which returns ``None`` after 24 h and would fall back
        to a thread shared by every conversation. ``turn_config`` is stored on the returned context.

        Sandbox: a standard agent uses its own ``enable_code_interpreter`` and ``resolve_provider``. A Chat
        turn has a code interpreter only when ``turn_config.sandbox_service`` (the App's default sandbox
        service, chosen by the Chat) is set: the provider is built from exactly that service (never the hidden
        agent's relationships, never the env default) and the session key is always
        ``conv_{agent_id}_{conversation_id}`` (``InternalChatSessionError`` otherwise). A provider that became
        unavailable or retired since the resolve degrades the turn to no code interpreter, like agents do.

        Returns:
            A fully populated :class:`AgentExecutionContext`.
        """
        # 1. Fetch agent (lightweight — no relationships)
        agent = self.agent_service.get_agent(db, agent_id, include_internal=True)
        if not agent:
            raise AgentUnavailableError()
        if agent.is_internal_chat != (turn_config is not None):
            raise AgentUnavailableError()
        if turn_config is not None and (
            turn_config.app_id != agent.app_id
            or (user_context or {}).get("app_id") not in (None, agent.app_id)
        ):
            # Cross-tenant guard before any side effect: same 404 as a missing agent.
            raise AgentUnavailableError()
        if turn_config is not None and not conversation_id:
            # The Chat creates its conversations explicitly (source=INTERNAL_CHAT); never auto-create
            # one with the default source. Raised before any side effect.
            raise HTTPException(status_code=400, detail="conversation_id is required for a chat turn")

        # 2. Access to this agent (app/tenant ownership, API key scope, etc.) is
        # verified by the caller (router) before this service is ever invoked —
        # see e.g. `_get_agent_or_404` in routers/internal/agents.py or
        # `validate_agent_ownership` in routers/public/v1 — so no redundant check here.

        # 3. Frozen-state guard (SaaS mode)
        if getattr(agent, 'is_frozen', False):
            raise HTTPException(
                status_code=403,
                detail="This agent is frozen because your subscription tier has been downgraded. "
                       "Please upgrade your plan or delete other resources to unfreeze it.",
            )

        # 3b. Administrative app block. Routers already refuse blocked apps; this is the last line
        # for every caller that does not go through them (scheduled runs, marketplace, approval
        # resumes/expiry, platform chatbot, and any future entry point).
        if db is not None:
            ensure_app_not_blocked(db, agent.app_id)

        # 4. System LLM quota (SaaS mode, no-op in self-managed)
        if db and _quota_user_id(user_context):
            from services.tier_enforcement_service import TierEnforcementService
            TierEnforcementService.check_system_llm_quota(db, _quota_user_id(user_context))

        # 5. Convert FileReference objects to plain dicts
        processed_files: List[Dict] = []
        if file_references:
            for file_ref in file_references:
                processed_files.append({
                    "filename": file_ref.filename,
                    "content": file_ref.content,
                    "type": file_ref.file_type,
                    "file_id": file_ref.file_id,
                    "file_path": file_ref.file_path,
                    "uploaded_this_turn": bool(
                        getattr(file_ref, "uploaded_this_turn", False)
                    ),
                })

        # 6. Resolve the conversation for any client-supplied conversation_id,
        #    then (for memory-enabled agents) derive or auto-create its session.
        #
        #    The conversation is fetched — and its ownership validated —
        #    whenever a conversation_id is provided, regardless of
        #    agent.has_memory, for two reasons:
        #
        #    - Security: a few steps below, conversation_id feeds into
        #      effective_conv_id, the sole key used for both the sandbox session
        #      (SandboxSessionService.session_key) and the local working
        #      directory — neither of which is otherwise scoped by
        #      app_id/user_id. If a client-supplied conversation_id were allowed
        #      to flow through unchecked for memory-less agents (including
        #      shared/marketplace agents), an attacker could iterate sequential
        #      conversation_id values and attach to another tenant's
        #      sandbox/working directory without ever owning that conversation.
        #      Conversations can be created for any agent — including
        #      memory-less ones — via `POST /{agent_id}/conversations` (see
        #      routers/public/v1/chat.py::create_conversation), so this check is
        #      meaningful in both cases.
        #    - Retrieval: the conversation's session_id is used further down to
        #      scope this session's temporary playground silos (uploaded
        #      media/document retrieval).
        #
        #    The LangGraph memory session is still only created for
        #    memory-enabled agents.
        session = None
        conversation = None
        from services.conversation_service import ConversationService

        if conversation_id:
            conversation = ConversationService.get_conversation(
                db=db,
                conversation_id=conversation_id,
                user_context=user_context,
                agent_id=agent_id,
                include_internal_chat=turn_config is not None,
            )
            if not conversation:
                raise HTTPException(
                    status_code=404, detail="Conversation not found or access denied"
                )

        if turn_config is not None:
            # Chat turn: the conversation always exists here (conversation_id is mandatory and was
            # validated above). Its session_id is the only source of the thread.
            if not getattr(conversation, "session_id", None):
                raise InternalChatSessionError("The chat conversation has no session_id")
        elif agent.has_memory:
            if conversation is None:
                conversation = ConversationService.create_conversation(
                    db=db,
                    agent_id=agent_id,
                    user_context=user_context,
                    title=None,
                )
                logger.info(
                    "Auto-created conversation %s for agent %s",
                    conversation.conversation_id,
                    agent_id,
                )
            session_suffix = conversation.session_id.replace(f"conv_{agent_id}_", "")
            session = await self.session_service.get_user_session(
                agent_id=agent_id,
                user_context=user_context,
                conversation_id=session_suffix,
            )

        # 6b. Files of a paused turn may still be on their way to output/: let them arrive before it is listed.
        # A conversation still waiting for an approval is refused by the caller right after: do not wait then.
        delivering_for = getattr(conversation, "conversation_id", None)
        if _running_pause_delivery(delivering_for) is not None and (
            resuming or db is None or _is_conversation_free(db, delivering_for)
        ):
            await _wait_for_pause_delivery(delivering_for, db)

        # 7. Re-query agent with all relationships eagerly loaded
        fresh_agent = self.agent_execution_repo.get_agent_with_relationships(db, agent_id)
        if not fresh_agent:
            raise HTTPException(status_code=404, detail="Agent not found in database")

        # 8. Build enhanced message + separate image files.
        await self._index_turn_uploads(fresh_agent, conversation, processed_files, db, turn_config=turn_config)
        message_files = self._select_message_files(
            fresh_agent, conversation, processed_files, db
        )
        enhanced_message, image_files = self._prepare_message_with_files(message, message_files)

        if turn_config is not None:
            session_id_for_cache = conversation.session_id
        else:
            session_id_for_cache = session.id if (fresh_agent.has_memory and session) else None
        effective_conv_id = conversation_id or (
            conversation.conversation_id if conversation else None
        )
        if turn_config is not None:
            turn_config.diagnostics.conversation_id = effective_conv_id

        # 9. Resolve working directory
        app_config = get_app_config()
        tmp_base = app_config['TMP_BASE_FOLDER']
        # Caller identity used to scope both the local workspace and (below,
        # step 11) the remote sandbox session when there's no conversation_id
        # to key on (has_memory=False agents, public embeds, marketplace).
        # Without this, every such caller for a given agent collapsed onto
        # the same "anon_{agent_id}" sandbox session and shared one remote
        # container/workspace across unrelated users.
        user_id = user_context.get('user_id', 'anonymous') if user_context else 'anonymous'
        app_id_ctx = user_context.get('app_id', 'default') if user_context else 'default'
        identity_session_id = f"user_{user_id}_app_{app_id_ctx}"
        if effective_conv_id:
            working_dir = _workspace_dir(tmp_base, "conversations", str(effective_conv_id))
        else:
            session_key = f"agent_{agent_id}_{identity_session_id}"
            working_dir = _workspace_dir(tmp_base, "persistent", session_key)

        workspace_paths = _ensure_local_workspace_layout(working_dir)
        output_dir = workspace_paths["output"]

        # 10. Snapshot published-output dir so finalize can exclude pre-existing files
        pre_existing_files: set = set()
        if os.path.isdir(output_dir):
            pre_existing_files = set(os.listdir(output_dir))

        # Copy attached files into the explicit input area for local
        # (non-file-sync) runs. Remote providers receive the same
        # input/<filename> paths below.
        for pf in processed_files:
            _filename = _safe_workspace_filename(pf.get("filename", ""))
            _file_path = pf.get("file_path")
            if not _filename or not _file_path:
                continue
            _abs_file_path = _attached_file_path(tmp_base, _file_path)
            if not _abs_file_path or not os.path.isfile(_abs_file_path):
                continue
            try:
                shutil.copy2(_abs_file_path, os.path.join(workspace_paths["input"], _filename))
            except Exception as _copy_exc:
                logger.warning(
                    "Could not copy attached file '%s' into workspace input: %s",
                    _filename,
                    _copy_exc,
                )

        # 11. Lazy sandbox session: derive a stable session key and bind a lazy handle/provider pair.
        # The actual sandbox is created only when code execution first needs it.
        # Remote workspace setup and input-file push happen at that same
        # first-use boundary.
        sandbox_handle = None
        sandbox_provider = None
        sandbox_session_key = None
        pre_existing_remote_files: set = set()

        chat_wants_sandbox = turn_config is not None and turn_config.sandbox_enabled
        chat_sandbox_service = None
        if chat_wants_sandbox and turn_config.sandbox_service_id is not None and working_dir:
            # Re-read the service by id (the ORM object in the frozen config may be expired or deleted since the
            # resolve): a vanished service degrades the turn, it never fails it.
            try:
                from repositories.internal_chat_repository import ChatOptionsRepository

                chat_sandbox_service = ChatOptionsRepository.sandbox_service_by_id(db, turn_config.sandbox_service_id)
            except Exception as exc:
                logger.warning("Chat sandbox service could not be loaded (%s)", type(exc).__name__)
            if chat_sandbox_service is None:
                turn_config.diagnostics.sandbox_degraded = True
        if (
            (turn_config is None and getattr(fresh_agent, 'enable_code_interpreter', False))
            or (chat_wants_sandbox and (chat_sandbox_service is not None or turn_config.sandbox_service_id is None))
        ) and working_dir:
            from tools.sandbox.factory import (
                provider_for_service,
                resolve_provider_and_service_id,
                SandboxProviderUnavailableError,
                SandboxServiceRetiredError,
            )
            from services.sandbox_session_service import SandboxSessionService

            if turn_config is not None and not effective_conv_id:
                # Never ``thread_`` / ``anon_``: a Chat sandbox is per conversation, or there is none.
                raise InternalChatSessionError("A chat turn with a code interpreter requires a conversation id")

            try:
                if turn_config is not None and turn_config.sandbox_service_id is None:
                    # No App default: the system default, via the factory's own env resolution (as for agents).
                    resolved_sandbox_provider, resolved_sandbox_service_id = resolve_provider_and_service_id(None)
                elif turn_config is not None:
                    # The App's default service resolved by the Chat: never a fallback to the system default.
                    resolved_sandbox_provider, resolved_sandbox_service_id = provider_for_service(
                        chat_sandbox_service,
                        app_id=turn_config.app_id,
                        resource_type="app_chat",
                        resource_id=agent_id,
                    )
                else:
                    resolved_sandbox_provider, resolved_sandbox_service_id = (
                        resolve_provider_and_service_id(fresh_agent)
                    )
            except SandboxProviderUnavailableError as exc:
                # A misconfigured/unavailable sandbox provider must not hard-fail
                # the whole chat turn — degrade gracefully by leaving the sandbox
                # fields unset. Callers (e.g. tools/agentTools.py) already treat
                # a None sandbox_handle/sandbox_provider as "code interpreter
                # unusable this turn" and continue with the rest of the chain.
                if isinstance(exc, SandboxServiceRetiredError):
                    # The resolution guard already logged the structured WARNING.
                    logger.debug("Sandbox provider unavailable for agent %s: sandbox service retired", agent_id)
                elif turn_config is not None:
                    logger.warning("Sandbox provider unavailable for the chat of agent %s (%s)", agent_id, type(exc).__name__)
                else:
                    logger.warning("Sandbox provider unavailable for agent %s: %s", agent_id, exc)
                resolved_sandbox_provider = None
                resolved_sandbox_service_id = None
                if turn_config is not None:
                    turn_config.diagnostics.sandbox_degraded = True
            except Exception as exc:
                if turn_config is None:
                    raise
                # Chat: a service row that changed or vanished under us degrades the turn, never fails it.
                logger.warning("Chat sandbox provider could not be built for agent %s (%s)", agent_id, type(exc).__name__)
                resolved_sandbox_provider = None
                resolved_sandbox_service_id = None
                turn_config.diagnostics.sandbox_degraded = True

            if resolved_sandbox_provider is not None:
                sandbox_session_key = SandboxSessionService.session_key(
                    agent_id,
                    effective_conv_id,
                    session_id=None if effective_conv_id else identity_session_id,
                )
                if turn_config is not None and sandbox_session_key != f"conv_{agent_id}_{effective_conv_id}":
                    # Defence in depth: the Chat key is ALWAYS per conversation.
                    raise InternalChatSessionError("Unexpected sandbox session key for a chat turn")

                # reuse the DB-bound payload-provider factory (the same
                # one tools/agentTools.py uses to wire create_skill_loader_tool) so the
                # re-activation loader can rebuild a SkillPackagePayload for a skill_id
                # without this module importing SkillPackageService/Repository directly.
                from services.skill_package_service import build_skill_tool_providers

                _skill_payload_provider, _, _ = build_skill_tool_providers()

                # Construct the proxy first (without a loader — `_reactivate_previous_skills`
                # needs the proxy itself, as its first argument, to read the "previously
                # active skills" registry), then attach the loader via `functools.partial`
                # afterward. This avoids the construction-order chicken-and-egg without a
                # late-binding closure over a not-yet-assigned local (the earlier round-1
                # shape relied on `sandbox_handle` only being read once `get()` actually
                # calls the loader, well after this block finished executing).
                sandbox_handle = _LazySandboxHandle(
                    session_key=sandbox_session_key,
                    provider=resolved_sandbox_provider,
                    working_dir=working_dir,
                    conversation=conversation,
                    db=db,
                    processed_files=processed_files,
                    tmp_base=tmp_base,
                    sandbox_service_id=resolved_sandbox_service_id,
                    owner=_sandbox_owner(user_context, turn_config),
                    chat=turn_config is not None,
                    on_create_failed=(
                        (lambda diag=turn_config.diagnostics: setattr(diag, "sandbox_degraded", True))
                        if turn_config is not None else None
                    ),
                )
                sandbox_handle._skills_loader = functools.partial(
                    _reactivate_previous_skills,
                    sandbox_handle,
                    resolved_sandbox_provider,
                    _skill_payload_provider,
                )
                sandbox_provider = _LazySandboxProvider(
                    resolved_sandbox_provider,
                    sandbox_handle,
                )

        return AgentExecutionContext(
            agent_id=agent_id,
            agent=agent,
            fresh_agent=fresh_agent,
            enhanced_message=enhanced_message,
            image_files=image_files,
            session=session,
            conversation=conversation,
            effective_conv_id=effective_conv_id,
            session_id_for_cache=session_id_for_cache,
            working_dir=working_dir,
            pre_existing_files=pre_existing_files,
            sandbox_handle=sandbox_handle,
            sandbox_provider=sandbox_provider,
            sandbox_session_key=sandbox_session_key,
            pre_existing_remote_files=pre_existing_remote_files,
            processed_files=processed_files,
            search_params=search_params,
            user_context=user_context,
            turn_config=turn_config,
        )

    def _sandbox_turn_expected_seconds(self) -> int:
        """Return the expected active-turn lease window for sandbox DB state."""
        try:
            import config as settings

            return max(1, int(getattr(settings, "SANDBOX_DEFAULT_TIMEOUT_S", 30)))
        except Exception:
            return 30

    def _begin_sandbox_turn(
        self,
        ctx: AgentExecutionContext,
        *,
        db: Session | None = None,
    ) -> bool:
        """Mark the sandbox as active for the whole model turn.

        Individual REPL calls still acquire nested leases, but this outer lease
        protects the sandbox while the model is thinking between tool calls.
        """
        if ctx.sandbox_handle is None or not ctx.sandbox_session_key:
            return False
        if (
            isinstance(ctx.sandbox_handle, _LazySandboxHandle)
            and not ctx.sandbox_handle.is_materialized()
        ):
            return False
        try:
            from services.sandbox_session_service import sandbox_session_service as _sss

            return bool(
                _sss.begin_use(
                    ctx.sandbox_session_key,
                    conversation=ctx.conversation,
                    db=db,
                    expected_seconds=self._sandbox_turn_expected_seconds(),
                    sandbox_service_id=getattr(ctx.sandbox_handle, "sandbox_service_id", None),
                )
            )
        except Exception as exc:
            if ctx.is_chat_turn:  # Chat: class name + session key only
                logger.warning(
                    "Could not mark sandbox turn active (key=%s, %s)", ctx.sandbox_session_key, type(exc).__name__
                )
            else:
                logger.warning(
                    "Could not mark sandbox turn active (key=%s): %s",
                    ctx.sandbox_session_key,
                    exc,
                    exc_info=True,
                )
            return False

    def _end_sandbox_turn(
        self,
        ctx: AgentExecutionContext,
        *,
        db: Session | None = None,
    ) -> None:
        """Clear the active-turn sandbox lease and refresh idle activity."""
        if ctx.sandbox_handle is None or not ctx.sandbox_session_key:
            return
        if (
            isinstance(ctx.sandbox_handle, _LazySandboxHandle)
            and not ctx.sandbox_handle.is_materialized()
        ):
            return
        try:
            from services.sandbox_session_service import sandbox_session_service as _sss

            _sss.end_use(
                ctx.sandbox_session_key,
                conversation=ctx.conversation,
                db=db,
                sandbox_service_id=getattr(ctx.sandbox_handle, "sandbox_service_id", None),
            )
        except Exception as exc:
            logger.debug(
                "Could not clear sandbox turn activity (key=%s): %s",
                ctx.sandbox_session_key,
                exc,
                exc_info=True,
            )

    async def _deliver_outputs_after_failure(self, ctx: AgentExecutionContext) -> None:
        """Best effort, bounded, never raises: save the files the sandbox already produced when a turn fails.

        A new turn's remote snapshot treats every file already in the sandbox as pre-existing, so a file written
        before a failed turn would never be delivered by the next one. Same pull as a normal turn, then the files
        are registered in the conversation.
        """
        try:
            await self._register_new_outputs(ctx)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not deliver sandbox outputs after a failed turn (%s)", type(exc).__name__)

    async def _register_new_outputs(self, ctx: AgentExecutionContext) -> list:
        """Pull the sandbox's new files and register what this turn added to ``output/``.

        Returns the new ``FileReference`` objects. The one delivery used at the end of a turn, after a failed Chat
        turn and when a run pauses for approval.
        """
        await self._pull_outputs(ctx)
        if not ctx.working_dir:
            return []
        output_dir = _ensure_local_workspace_layout(ctx.working_dir)["output"]
        with redacted_logs(ctx.is_chat_turn):  # Chat: no file names / error text in sync errors
            new_files = await FileManagementService().sync_output_files(
                working_dir=output_dir,
                agent_id=ctx.agent_id,
                user_context=ctx.user_context,
                conversation_id=str(ctx.effective_conv_id) if ctx.effective_conv_id else None,
                exclude_filenames=ctx.pre_existing_files,
            )
        if new_files:  # a second delivery with this context must not register them again
            ctx.pre_existing_files = ctx.pre_existing_files | {f.filename for f in new_files}
        return new_files

    def _start_pause_delivery(self, ctx: AgentExecutionContext) -> "asyncio.Task[PauseDelivery]":
        """Deliver, in its own task, the files produced so far by a run that paused for approval.

        Done at the pause because the resumed turn treats them as already there (and the sandbox may be gone by
        then). The task runs to its end whatever happens to the request (it uses no request DB session) and never
        raises.
        """
        if isinstance(ctx.sandbox_handle, _LazySandboxHandle):
            ctx.sandbox_handle.detach_from_request()

        async def deliver() -> PauseDelivery:
            try:
                files = _files_data(await self._register_new_outputs(ctx))
                return PauseDelivery(tuple(files), skipped=getattr(ctx, "outputs_undelivered", 0))
            except Exception as exc:  # noqa: BLE001 - the pause must still be answered
                logger.warning("Could not deliver sandbox outputs at an approval pause (%s)", type(exc).__name__)
                return PauseDelivery(skipped=max(1, getattr(ctx, "outputs_undelivered", 0)))

        key = getattr(ctx, "effective_conv_id", None)
        task = asyncio.ensure_future(deliver())
        _pause_deliveries[key] = task

        def forget(done: asyncio.Task) -> None:
            if _pause_deliveries.get(key) is done:
                del _pause_deliveries[key]

        task.add_done_callback(forget)
        return task

    async def _await_pause_delivery(self, task: "asyncio.Task[PauseDelivery]") -> PauseDelivery:
        """The delivery's result, or ``pending`` when it takes longer than a response should wait."""
        done, _ = await asyncio.wait({task}, timeout=PAUSE_RESPONSE_WAIT_S)  # never cancels the task
        return task.result() if done else PauseDelivery(pending=True)

    async def _deliver_pause_outputs(self, ctx: AgentExecutionContext) -> PauseDelivery:
        return await self._await_pause_delivery(self._start_pause_delivery(ctx))

    async def handle_chat_step_limit(self, ctx: AgentExecutionContext, exc: BaseException) -> None:
        """A Chat turn ended with ``GraphRecursionError``: keep everything, save outputs, log counts only."""
        diag = ctx.turn_config.diagnostics
        diag.step_limit_reached = True
        logger.info(
            "Chat turn reached the step limit: conversation_id=%s turn=%s model_calls=%d tool_calls=%d tools=%s (%s)",
            diag.conversation_id, diag.turn_id, diag.model_calls, sum(diag.tool_counts.values()),
            dict(sorted(diag.tool_counts.items())), type(exc).__name__,
        )
        await self._deliver_outputs_after_failure(ctx)

    def _release_turn_lease(self, ctx: AgentExecutionContext) -> None:
        """Release the turn's sandbox lease taken at first materialisation (see ``_take_turn_lease``).

        Idempotent and safe to call on every exit path (success, tool/model error, timeout, cancellation): it ends
        the use exactly once, and does nothing where no lease was taken (never materialised, busy-rejected).
        """
        handle = ctx.sandbox_handle
        if not isinstance(handle, _LazySandboxHandle) or not ctx.sandbox_session_key:
            return
        if not handle.release_turn_lease():
            return
        try:
            from services.sandbox_session_service import sandbox_session_service as _sss

            _sss.end_use(ctx.sandbox_session_key, conversation=None, db=None,
                         sandbox_service_id=getattr(handle, "sandbox_service_id", None))
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not release the sandbox turn lease (key=%s, %s)",
                           ctx.sandbox_session_key, type(exc).__name__)

    async def _pull_outputs(self, ctx: AgentExecutionContext) -> None:
        """Deliver the sandbox's new ``output/`` files to the local output dir (once per turn; never raises).

        Bounded by the ``SANDBOX_PULL_*`` limits and time budget and run off the event loop, so a slow, failing
        or oversized pull can neither stall the loop nor turn a completed answer into a failed turn: the answer
        is kept and the files are skipped. A Chat turn reports the undelivered count as a turn warning; its logs
        carry class names, the session key and counts only.
        """
        if ctx.outputs_pulled:
            return
        ctx.outputs_pulled = True
        sandbox_handle = ctx.sandbox_handle
        if isinstance(sandbox_handle, _LazySandboxHandle):
            if sandbox_handle.is_materialized():
                ctx.pre_existing_remote_files = sandbox_handle.pre_existing_remote_files
                sandbox_handle = sandbox_handle.get_if_created()
            else:
                sandbox_handle = None

        if sandbox_handle is None:
            if ctx.sandbox_provider is not None:
                logger.debug("sandbox was never materialised this turn; no remote pull")
            return
        provider = ctx.sandbox_provider
        if provider is None or not ctx.working_dir or not provider.requires_file_sync:
            return
        chat = ctx.is_chat_turn
        try:
            from services.sandbox_output_pull import pull_outputs
            from services.sandbox_session_service import sandbox_session_service as _sss

            output_dir = _ensure_local_workspace_layout(ctx.working_dir)["output"]
            service_id = getattr(ctx.sandbox_handle, "sandbox_service_id", None)
            session_key = ctx.sandbox_session_key

            def lease():
                # No ORM object crosses into the worker thread: the persisted-state helpers resolve the
                # conversation from the ``conv_<agent>_<id>`` key.
                return _sss.use(session_key, conversation=None, db=None, expected_seconds=30,
                                sandbox_service_id=service_id)

            outcome = await pull_outputs(
                provider, sandbox_handle,
                is_output_file=_is_remote_output_file, to_relative=_remote_workspace_relative,
                pre_existing=set(ctx.pre_existing_remote_files), output_dir=output_dir, lease=lease,
                chat=chat, log_key=str(session_key),
            )
        except Exception as exc:  # noqa: BLE001 - the answer must survive any pull problem
            logger.warning("Sandbox output pull could not run (%s)", type(exc).__name__)
            return
        ctx.outputs_undelivered = outcome.undelivered
        if outcome.undelivered or outcome.pulled:
            logger.info(
                "sandbox pull (key=%s): pulled=%d skipped=%d incomplete=%s",
                ctx.sandbox_session_key, outcome.pulled, outcome.skipped, outcome.incomplete,
            )
        if outcome.undelivered and chat:
            ctx.turn_config.diagnostics.report_outputs_skipped(outcome.undelivered)

    async def _finalize_turn(
        self,
        ctx: AgentExecutionContext,
        raw_response: Any,
        db: Session,
        assistant_message_id: Optional[str] = None,
        on_turn_completed: Optional[TurnCompletedHook] = None,
        execution_event_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Run all post-processing steps for one agent chat turn.

        1. Sync output files written to the working dir.
        2. Inject file:// markers into the response text.
        3. Parse the response with the agent's output parser.
        4. Update the agent request count (never for the internal chat agent: that row is
           shared by every user of the App and must not be written during a chat turn).
        5. Touch the session to keep it alive.
        6. Record system LLM usage (SaaS mode); a chat turn bills the turn's own AI service.
        7. Increment the conversation message count.
        8. Chat turns only: add ``assistant_message_id`` to the result and run the
           ``on_turn_completed`` hook (see below).

        Completion hook contract (chat turns): ``await hook(TurnCompleted(...))`` runs exactly
        once per completed turn, after the conversation counters were committed (step 7), in the
        request session, inside a SAVEPOINT. It returns a JSON-ready dict (stored as
        ``result["turn"]``) or None. On success ``_finalize_turn`` releases the savepoint and
        commits the hook's writes itself (the hook must not commit). On failure (or
        cancellation) only the savepoint is rolled back, so earlier uncommitted turn writes are
        kept; a failure is logged, ``turn`` is None and the response is not failed. A non-JSON
        ``turn`` is dropped with a WARNING. The hook may read only ids/names from ``turn_config``.

        Args:
            ctx: The context produced by :meth:`_prepare_turn`.
            raw_response: The raw string/dict returned by :meth:`_execute_agent_async`.
            db: Active SQLAlchemy session.

        Returns:
            A dict with keys ``response``, ``agent_id``, ``conversation_id``,
            ``metadata``, ``parsed_response``, ``effective_conv_id``, and
            ``files_data`` (used by the streaming path to emit the ``done`` event).
        """
        import re as _re
        from tools.agentTools import parse_agent_response

        response = raw_response
        files_data: List[Dict[str, Any]] = []

        # 1 + 2. Pull the sandbox's new files (bounded, in a worker thread, never failing the answer; a streaming
        # Chat turn already did, before its grace window), register what the turn produced and inject the markers.
        new_files = await self._register_new_outputs(ctx)
        if new_files:
            response = _inject_file_markers(response, new_files)
            files_data = _files_data(new_files)

        # 3. Parse response
        parsed_response = parse_agent_response(response, ctx.agent)

        # 4. Update request count (UPDATE on the shared Agent row: skipped for the internal agent)
        # Question about the shared Agent row (not the turn): never UPDATE the internal agent's row.
        if not ctx.agent.is_internal_chat:
            self._update_request_count(ctx.agent, db)

        # 5. Touch session
        if ctx.session:
            await self.session_service.touch_session(ctx.session.id)

        # 6. Record system LLM usage (SaaS mode — no-op for own-key services)
        if ctx.is_chat_turn:
            # Plain snapshot: ctx.turn_config.ai_service is expired and may have been deleted.
            uses_system_llm = ctx.turn_config.ai_service_is_system
        else:
            ai_svc = ctx.fresh_agent.ai_service
            uses_system_llm = ai_svc is not None and getattr(ai_svc, 'app_id', 'NOT_NULL') is None
        if (
            uses_system_llm
            and db
            and _quota_user_id(ctx.user_context)
        ):
            try:
                from services.usage_tracking_service import UsageTrackingService
                UsageTrackingService.record_system_llm_call(db, _quota_user_id(ctx.user_context))
                # The request-count update commits before this write; persist usage
                # here so turns without a conversation are not rolled back on close.
                db.commit()
            except Exception as _usage_exc:
                logger.warning(
                    "Failed to record system LLM usage: %s", _usage_exc, exc_info=True
                )

        # 7. Update conversation message count
        if ctx.conversation:
            from services.conversation_service import ConversationService

            if isinstance(parsed_response, list):
                try:
                    text_parts = [
                        item.get("text", "")
                        for item in parsed_response
                        if isinstance(item, dict) and item.get("type") == "text"
                    ]
                    last_message_preview = " ".join(text_parts)[:200]
                except Exception:
                    last_message_preview = str(parsed_response)[:200]
            else:
                last_message_preview = (
                    parsed_response[:200]
                    if isinstance(parsed_response, str)
                    else str(parsed_response)[:200]
                )

            last_message_preview = _re.sub(
                r'!\[[^\]]*\]\(file://[^\)]*\)', '[imagen]', last_message_preview
            )
            last_message_preview = _re.sub(
                r'\[📎[^\]]*\]\(file://[^\)]*\)', '[archivo]', last_message_preview
            )
            last_message_preview = last_message_preview.strip() or '[imagen generada]'

            ConversationService.increment_message_count(
                db=db,
                conversation_id=ctx.conversation.conversation_id,
                last_message=last_message_preview,
                increment_by=2,
            )

        result = {
            "response": parsed_response,
            "agent_id": ctx.agent_id,
            "conversation_id": (
                ctx.conversation.conversation_id if ctx.conversation else None
            ),
            "metadata": {
                "agent_name": ctx.agent.name,
                "agent_type": ctx.agent.type,
                "files_processed": len(ctx.processed_files),
                "has_memory": ctx.agent.has_memory,
                # Only when > 0: sandbox output files that could not be delivered (limits / time / errors).
                # The answer text is never touched; the Chat reports the same count as a turn warning instead.
                **(
                    {"outputs_skipped": ctx.outputs_undelivered}
                    if ctx.outputs_undelivered and not ctx.is_chat_turn else {}
                ),
            },
            # Fields used by the streaming path to emit the done event
            "parsed_response": parsed_response,
            "effective_conv_id": ctx.effective_conv_id,
            "files_data": files_data,
        }

        # 8. Chat turns: expose the final AIMessage id and let the Chat service persist the turn.
        if ctx.is_chat_turn:
            result["assistant_message_id"] = assistant_message_id
            result["turn"] = await self._run_turn_completed_hook(
                ctx, db, assistant_message_id, on_turn_completed, execution_event_id
            )
        return result

    @staticmethod
    async def _run_turn_completed_hook(
        ctx: AgentExecutionContext,
        db: Optional[Session],
        assistant_message_id: Optional[str],
        hook: Optional[TurnCompletedHook],
        execution_event_id: Optional[str] = None,
    ) -> Optional[dict]:
        """Run the chat completion hook in a SAVEPOINT; never fails the (already answered) turn."""
        if hook is None:
            return None
        event = TurnCompleted(
            conversation_id=ctx.effective_conv_id,
            assistant_message_id=assistant_message_id,
            user_context=ctx.user_context,
            turn_config=ctx.turn_config,
            # Streaming keeps the event id in the context; the sync path reports it via TurnOutcome.
            execution_event_id=execution_event_id or (ctx.user_context or {}).get("current_event_id"),
        )
        try:
            if db is not None:
                # Make sure everything the turn wrote so far (usage increment, counters) is
                # committed BEFORE the hook's savepoint, whatever increment_message_count did.
                # Inside the try: a failed COMMIT must also be rolled back, or the request
                # session is left unusable for the cleanup that follows.
                try:
                    db.commit()
                    # The context manager rolls back only the savepoint on any exception,
                    # including CancelledError (re-raised below), so a cancelled hook holds no lock.
                    with db.begin_nested():
                        async with asyncio.timeout(HOOK_TIMEOUT_S):
                            turn = await hook(event)
                    db.commit()
                except BaseException:
                    db.rollback()  # end the transaction the failed/cancelled hook left open
                    raise
            else:
                async with asyncio.timeout(HOOK_TIMEOUT_S):
                    turn = await hook(event)
        except Exception as exc:
            # Only a chat turn has a hook; a DB error text can carry the persisted message.
            log_turn_failure(
                logger, "on_turn_completed hook failed", exc, chat_turn=True,
                agent_id=ctx.agent_id, conversation_id=ctx.effective_conv_id,
            )
            return None
        if turn is None:
            return None
        try:
            json.dumps(turn)
        except (TypeError, ValueError):
            logger.warning(
                "on_turn_completed returned a non-JSON-serializable value for conversation %s; dropped",
                ctx.effective_conv_id,
            )
            return None
        return turn

    async def execute_agent_ocr(
        self, 
        agent_id: int, 
        pdf_file: UploadFile,
        user_context: Dict = None,
        for_api: bool = False,  # True for public API, False for playground
        db: Session = None
    ) -> Dict[str, Any]:
        """
        Execute OCR processing - used by both playground and public API
        
        Args:
            agent_id: ID of the OCR agent
            pdf_file: PDF file to process
            user_context: User context (api_key, user_id, etc.)
            
        Returns:
            Dict containing OCR processing results
        """
        try:
            # Get OCR agent
            agent = self.agent_service.get_agent(db, agent_id, agent_type='ocr_agent')
            if not agent or not isinstance(agent, OCRAgent):
                raise HTTPException(status_code=404, detail="OCR Agent not found")
            
            # Access to this agent is verified by the caller (router) before this
            # service is invoked; the administrative block is re-checked here.
            ensure_app_not_blocked(db, agent.app_id)

            # Validate PDF file
            if not pdf_file.filename.lower().endswith('.pdf'):
                raise HTTPException(status_code=400, detail="Only PDF files are allowed")
            
            # Save PDF to temporary location
            temp_pdf_path = await self._save_uploaded_file(pdf_file)
            
            try:
                # Process PDF using existing tools
                result = await self._process_pdf_with_ocr(agent, temp_pdf_path, db)
                
                # Update request count
                self._update_request_count(agent, db)
                
                if for_api:
                    # Public API: Return just the structured content (output parser result)
                    return result.get("content", result)
                else:
                    # Playground: Return full result with metadata for UI
                    content = result.get("content", "")
                    if isinstance(content, dict):
                        import json
                        extracted_text = json.dumps(content, indent=2, ensure_ascii=False)
                    else:
                        extracted_text = str(content)
                    
                    return {
                        "result": result,
                        "agent_id": agent_id,
                        "extracted_text": extracted_text,
                        "metadata": {
                            "agent_name": agent.name,
                            "pdf_filename": pdf_file.filename,
                            "pages_processed": len(result.get("pages", [])),
                            "confidence": result.get("confidence", 0.0)
                        }
                    }
                
            finally:
                # Clean up temporary file
                if os.path.exists(temp_pdf_path):
                    os.remove(temp_pdf_path)
                    
        except (HTTPException, ServiceRetiredError):
            raise
        except Exception as e:
            logger.error(f"Error executing OCR agent: {str(e)}")
            raise HTTPException(status_code=500, detail=f"OCR processing failed: {str(e)}")
    
    async def reset_agent_conversation(
        self, 
        agent_id: int,
        user_context: Dict = None,
        db: Session = None
    ) -> bool:
        """
        Reset conversation - used by both playground and public API
        
        Args:
            agent_id: ID of the agent
            user_context: User context (api_key, user_id, etc.)
            
        Returns:
            True if reset successful
        """
        try:
            # Get agent
            agent = self.agent_service.get_agent(db, agent_id)
            if not agent:
                raise HTTPException(status_code=404, detail=_AGENT_NOT_FOUND)
            
            # Access to this agent is verified by the caller (router) before this
            # service is invoked.

            from services.conversation_service import ConversationService
            from services.repository_storage import RepositoryBusyError

            conversation_id = user_context.get("conversation_id") if user_context else None

            # Resolve the real conversation up front so memory/checkpointer
            # operations key off its actual session_id (thread key) rather than
            # the integer conversation_id, which would generate a non-existent
            # session and miss both the in-memory reset and the checkpointer.
            conversation = None
            if conversation_id and db:
                conversation = ConversationService.get_conversation(
                    db, conversation_id, user_context, agent_id
                )

            # Reset the in-memory session if memory enabled. Use the real session
            # suffix (conv_{agent_id}_{uuid} -> uuid) so the cached session is hit.
            if agent.has_memory:
                from services.agent_cache_service import CheckpointerCacheService

                # Rebuild the exact key execution used, so the reset targets the
                # live in-memory session AND its Postgres checkpointer thread.
                # For a real conversation that key is the session_id *suffix*
                # (conv_{agent_id}_{uuid} -> {uuid}); the raw integer
                # conversation_id would derive a different, unused key and the
                # reset would silently do nothing (see the note above).
                memory_context = dict(user_context or {})
                if conversation is not None and conversation.session_id:
                    memory_context["conversation_id"] = conversation.session_id.replace(
                        f"conv_{agent_id}_", ""
                    )
                elif conversation_id:
                    # conversation_id supplied but unresolved for this caller:
                    # refuse, consistent with _prepare_turn and the sandbox
                    # teardown below, rather than reset an unrelated session.
                    raise HTTPException(
                        status_code=404, detail="Conversation not found or access denied"
                    )
                # else: no conversation_id at all (e.g. public API) -> fall back
                # to the user-derived session key (oauth_/api_).

                session = await self.session_service.get_user_session(
                    agent_id, memory_context, memory_context.get("conversation_id")
                )
                if session:
                    await CheckpointerCacheService.invalidate_checkpointer_async(
                        agent_id, session.id
                    )
                    logger.info(
                        f"Invalidated checkpointer for agent {agent_id}, session {session.id}"
                    )

                # Drop the in-memory session last, once its checkpointer thread
                # is gone (reset_user_session regenerates the same key).
                await self.session_service.reset_user_session(agent_id, memory_context)

            # Destroy any active sandbox for this conversation session (IT-1)
            if agent.enable_code_interpreter:
                from services.sandbox_session_service import sandbox_session_service, SandboxSessionService
                # conversation_id may only be defined when has_memory is True
                _reset_conv_id = user_context.get("conversation_id") if user_context else None

                # Validate ownership BEFORE destroying anything: a client-supplied
                # conversation_id must not let one user tear down another user's
                # live sandbox session just by guessing/iterating the id.
                if _reset_conv_id and db:
                    if not conversation:
                        raise HTTPException(
                            status_code=404,
                            detail="Conversation not found or access denied",
                        )
                # Conversation deletion owns sandbox teardown when the row has
                # been resolved. Destroy directly only for session resets that
                # do not have a database conversation to delete.
                if not conversation:
                    _sandbox_key = SandboxSessionService.session_key(agent_id, _reset_conv_id)
                    sandbox_session_service.destroy(_sandbox_key)
                    logger.info(f"Sandbox destroyed on conversation reset for key {_sandbox_key}")

            # Clear all attached files for this user/agent session
            from services.file_management_service import FileManagementService
            removed = await FileManagementService().remove_all_attached_files(agent_id, user_context)
            logger.info(f"Conversation reset for agent {agent_id} - cleared {removed} files")

            # Tear down the conversation: playground temp media (silo + repo +
            # vectors), the LangGraph checkpointer (keyed by the real session_id),
            # and the Conversation row — all handled correctly by the service so
            # the reset path does not duplicate (and mis-key) that logic.
            if conversation and db:
                try:
                    await ConversationService.delete_conversation(
                        db, conversation_id, user_context
                    )
                    logger.info(
                        f"Deleted conversation {conversation_id} during reset for agent {agent_id}"
                    )
                except RepositoryBusyError:
                    raise  # 409: the conversation and its temp media stay, already without history or files; retry
                except Exception as e:
                    logger.error(f"Error deleting conversation during reset: {e}")

            return True

        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Error resetting agent conversation: {str(e)}")
            raise HTTPException(status_code=500, detail=f"Reset failed: {str(e)}")
    
    async def get_conversation_history(
        self,
        agent_id: int,
        user_context: Dict = None,
        db: Session = None
    ) -> List[Dict[str, str]]:
        """
        Get conversation history - used by playground to load existing conversation
        
        Args:
            agent_id: ID of the agent
            user_context: User context (api_key, user_id, etc.)
            
        Returns:
            List of messages with role and content
        """
        try:
            # Get agent
            agent = self.agent_service.get_agent(db, agent_id)
            if not agent:
                raise HTTPException(status_code=404, detail=_AGENT_NOT_FOUND)
            
            # Access to this agent is verified by the caller (router) before this
            # service is invoked.

            # Get conversation history if memory enabled
            if agent.has_memory:
                # Get the session to find the session_id
                session = await self.session_service.get_user_session(agent_id, user_context)
                if session:
                    # Get history from checkpointer
                    from services.agent_cache_service import CheckpointerCacheService
                    history = await CheckpointerCacheService.get_conversation_history_async(agent_id, session.id)
                    logger.info(f"Retrieved {len(history)} messages for agent {agent_id}, session {session.id}")
                    
                    # Clean history for frontend display (handle multimodal content)
                    cleaned_history = []
                    for msg in history:
                        if not isinstance(msg, dict):
                            continue
                            
                        content = msg.get("content")
                        parsed_content = content

                        # Some backends store the content as a string representation of the list
                        if isinstance(content, str):
                            stripped_content = content.strip()
                            if stripped_content.startswith("[") and "type" in stripped_content:
                                try:
                                    parsed_content = json.loads(stripped_content)
                                except json.JSONDecodeError:
                                    try:
                                        parsed_content = ast.literal_eval(stripped_content)
                                    except (ValueError, SyntaxError):
                                        parsed_content = content
                        
                        # If content is a list (multimodal structure), extract the text for display
                        if isinstance(parsed_content, list):
                            text_parts = []
                            has_image = False
                            for item in parsed_content:
                                if isinstance(item, dict):
                                    if item.get("type") == "text":
                                        text_parts.append(item.get("text", ""))
                                    elif item.get("type") == "image_url":
                                        has_image = True
                            
                            display_text = " ".join(text_parts)
                            # If we have an image but no text (or just whitespace), add a placeholder
                            if not display_text.strip() and has_image:
                                display_text = "[Imagen adjunta]"
                                
                            # Create a copy to avoid modifying the original cache
                            clean_msg = msg.copy()
                            clean_msg["content"] = display_text
                            cleaned_history.append(clean_msg)
                        else:
                            cleaned_history.append(msg)

                    # Resolve [IMAGE:{block_id}] placeholders to inline file:// markers
                    from services.conversation_service import _resolve_image_placeholders
                    resolved_history = []
                    for msg in cleaned_history:
                        if msg.get("role") == "agent" and isinstance(msg.get("content"), str) and "[IMAGE:" in msg["content"]:
                            resolved_msg = msg.copy()
                            resolved_msg["content"] = await _resolve_image_placeholders(
                                msg["content"],
                                agent_id=agent_id,
                                user_context=user_context,
                                conversation_id=None,
                            )
                            resolved_history.append(resolved_msg)
                        else:
                            resolved_history.append(msg)
                    return resolved_history

            return []

        except Exception as e:
            logger.error(f"Error getting conversation history: {str(e)}")
            return []
    
    async def _process_files_for_agent(self, files: List[UploadFile], agent: Agent) -> List[Dict]:
        """Process files for agent consumption using existing PDF tools"""
        processed_files = []
        
        for file in files:
            try:
                # Save file temporarily
                temp_path = await self._save_uploaded_file(file)
                
                # Process based on file type IN THREAD POOL (blocking I/O)
                loop = asyncio.get_event_loop()
                file_data = await loop.run_in_executor(
                    self._executor,
                    self._process_single_file,
                    temp_path, file.filename
                )
                
                if file_data:
                    processed_files.append(file_data)
                
                # Clean up
                if os.path.exists(temp_path):
                    os.remove(temp_path)
                    
            except Exception as e:
                logger.error(f"Error processing file {file.filename}: {str(e)}")
                continue
        
        return processed_files
    
    def _process_single_file(self, temp_path: str, filename: str) -> Optional[Dict]:
        """Synchronous file processing - called in thread pool"""
        try:
            if filename.lower().endswith('.pdf'):
                # Use existing PDF tools (blocking I/O)
                text_content = extract_text_from_pdf(temp_path)
                return {
                    "filename": filename,
                    "content": text_content,
                    "type": "pdf"
                }
            else:
                # Handle other file types (blocking I/O)
                with open(temp_path, 'r') as f:
                    content = f.read()
                return {
                    "filename": filename,
                    "content": content,
                    "type": "text"
                }
        except Exception as e:
            logger.error(f"Error in _process_single_file: {str(e)}")
            return None
    
    async def _process_pdf_with_ocr(self, agent: OCRAgent, pdf_path: str, db: Session) -> Dict[str, Any]:
        """Process PDF using OCR workflow respecting output parser/data structure"""
        # Run all OCR processing in thread pool (blocking operations: PDF parsing, LLM calls, etc.)
        loop = asyncio.get_event_loop()
        # copy_context so the service call context reaches the worker thread (lifecycle log fields)
        ctx = contextvars.copy_context()
        result = await loop.run_in_executor(
            self._executor,
            functools.partial(ctx.run, self._process_pdf_with_ocr_sync, agent, pdf_path, db),
        )
        return result
    
    def _process_pdf_with_ocr_sync(self, agent: OCRAgent, pdf_path: str, db: Session) -> Dict[str, Any]:
        """Synchronous OCR processing - called in thread pool"""
        try:
            # Re-load agent with all relationships
            ocr_agent_id = agent.agent_id
            agent = self.agent_execution_repo.get_ocr_agent_with_relationships(db, ocr_agent_id)
            
            if not agent:
                raise ValueError(f"Agent {ocr_agent_id} not found")
            
            # Get output parser if configured - this is CRITICAL for structured output
            pydantic_class = None
            if agent.output_parser_id:
                try:
                    # Get the output parser definition using repository
                    output_parser = self.agent_execution_repo.get_output_parser_by_id(db, agent.output_parser_id)
                    
                    if output_parser and output_parser.fields:
                        logger.info(f"Found output parser: {output_parser.name} with fields: {output_parser.fields}")
                        # Create pydantic model from schema like in original
                        pydantic_class = create_model_from_json_schema(
                            output_parser.fields,
                            output_parser.name
                        )
                        logger.info(f"Output parser model created successfully: {output_parser.name} -> {pydantic_class}")
                    else:
                        logger.warning(f"Output parser {agent.output_parser_id} not found or has no fields")
                    
                except Exception as e:
                    logger.warning(f"Failed to load output parser: {str(e)}")
            
            # Check if PDF has text
            has_text = check_pdf_has_text(pdf_path)
            
            if has_text and False:
                # Extract text directly
                text_content = extract_text_from_pdf(pdf_path)
                logger.info(f"Extracted text from PDF: {len(text_content)} characters")
                
                # Process with text model and output parser if available
                if agent.text_system_prompt and agent.service_id and pydantic_class:
                    try:
                        text_model = get_llm(agent, is_vision=False)
                        if text_model:
                            logger.info("Processing text with LLM and output parser")
                            # Use the output parser to structure the data
                            structured_data = get_data_from_extracted_text(
                                text_content,
                                text_model,
                                pydantic_class,
                                agent.text_system_prompt,
                                text_content,
                                os.path.basename(pdf_path)
                            )
                            
                            logger.info(f"Structured data result: {structured_data}")
                            
                            return {
                                "method": "text_extraction_with_llm",
                                "content": structured_data,
                                "extracted_text": text_content,
                                "confidence": 0.9
                            }
                    except ServiceRetiredError:
                        raise
                    except Exception as e:
                        logger.error(f"Error processing with LLM and output parser: {str(e)}", exc_info=True)
                
                # If no text model or output parser, return raw text
                logger.info("No text model or output parser configured, returning raw text")
                return {
                    "method": "text_extraction",
                    "content": text_content,
                    "extracted_text": text_content,
                    "confidence": 0.9
                }
            else:
                # Convert to images and process with vision
                app_config = get_app_config()
                images_dir = app_config['IMAGES_PATH']
                os.makedirs(images_dir, exist_ok=True)
                
                image_paths = convert_pdf_to_images(pdf_path, images_dir)
                logger.info(f"Converted PDF to {len(image_paths)} images")
                
                # Process images with vision model
                vision_results = []
                for i, image_path in enumerate(image_paths):
                    try:
                        base64_image = convert_image_to_base64(image_path)
                        
                        # Get vision model
                        vision_model = get_llm(agent, is_vision=True)
                        if not vision_model:
                            raise ValueError("Vision model not found")
                        
                        # Extract text from image
                        vision_result = extract_text_from_image(
                            base64_image, 
                            agent.vision_system_prompt, 
                            vision_model, 
                            f"Page {i+1}"
                        )
                        vision_results.append({
                            "page": i + 1,
                            "extracted_text": vision_result
                        })
                        
                        # Clean up image file
                        try:
                            os.remove(image_path)
                        except OSError:
                            pass
                            
                    except ServiceRetiredError:
                        raise
                    except Exception as e:
                        logger.warning(f"Error processing image {i+1}: {str(e)}")
                        continue
                
                # Process with text model if available and we have vision results
                if agent.text_system_prompt and agent.service_id and vision_results:
                    try:
                        text_model = get_llm(agent, is_vision=False)
                        if text_model:
                            # Format data with text model using output parser
                            formatted_result = format_data_with_text_llm(
                                vision_results, 
                                text_model, 
                                pydantic_class, 
                                agent.text_system_prompt, 
                                "", 
                                os.path.basename(pdf_path)
                            )
                            
                            # Get final structured document data
                            final_result = get_document_data_from_pages(
                                agent.text_system_prompt,
                                formatted_result,
                                pydantic_class,
                                text_model,
                                "",
                                os.path.basename(pdf_path)
                            )
                            
                            return {
                                "method": "vision_and_text",
                                "content": final_result,
                                "extracted_text": vision_results,
                                "confidence": 0.8
                            }
                    except ServiceRetiredError:
                        raise
                    except Exception as e:
                        logger.warning(f"Error processing with text model: {str(e)}")
                
                # Return vision results directly
                return {
                    "method": "vision_only",
                    "content": vision_results,
                    "extracted_text": vision_results,
                    "confidence": 0.7
                }
                
        except ServiceRetiredError:
            raise
        except Exception as e:
            logger.error(f"Error processing PDF with OCR: {str(e)}")
            raise
    
    async def _index_turn_uploads(
        self,
        agent: Agent,
        conversation: Any,
        processed_files: List[Dict],
        db: Optional[Session],
        turn_config: Optional["ResolvedChatConfig"] = None,
    ) -> None:
        """Vectorize documents uploaded with this request into the conversation's temp silo.

        Chat turns (``turn_config`` given) index in a worker thread on a session of its own, bounded by the Chat's
        attachment timeout and the per-embedding-service cap; a file that could not be indexed in time simply stays in
        the prompt. The busy marker is renewed after this step (right before the model), so slow indexing cannot
        outlive it. Other channels keep the original behaviour.

        Public API calls upload and chat in one request, so nothing indexed the
        file beforehand. Only memory-enabled agents keep a temp silo: later
        turns retrieve the document via RAG once it falls out of the memory
        window. Failures are logged — this turn still gets the full content.
        """
        if not agent.has_memory or db is None:
            return
        session_id = getattr(conversation, "session_id", None)
        if not session_id:
            return

        from services.playground_media_service import PlaygroundMediaService, is_vectorizable_file

        loop = asyncio.get_running_loop()
        deadline = None
        if turn_config is not None:
            budget = float(getattr(settings, "ATTACHMENT_INDEXING_TURN_BUDGET_S", 120) or 0)
            deadline = monotonic() + budget if budget > 0 else None
            # Indexing is slow I/O: do not hold the request's pooled connection while it runs. The objects the
            # turn already loaded stay usable (``expire_on_commit`` off for this commit).
            if db is not None:
                _previous_expire = db.expire_on_commit
                try:
                    db.expire_on_commit = False
                    db.commit()
                finally:
                    db.expire_on_commit = _previous_expire
        skipped_for_budget = 0
        for file_data in processed_files:
            if not (
                file_data.get("uploaded_this_turn")
                and is_vectorizable_file(file_data.get("type"), file_data.get("filename"))
                and file_data.get("content")
            ):
                continue
            if turn_config is not None:
                from services.chat_attachment_service import ChatAttachmentService

                remaining = None if deadline is None else deadline - monotonic()
                if remaining is not None and remaining <= 0:
                    skipped_for_budget += 1  # out of the turn's indexing budget: the file stays in the prompt
                    continue
                try:
                    await ChatAttachmentService.vectorize_in_worker(
                        app_id=agent.app_id, agent_id=agent.agent_id, session_id=session_id,
                        file_id=file_data["file_id"], filename=file_data["filename"],
                        file_path=file_data.get("file_path"), content=file_data["content"],
                        embedding_service_id=None,
                        timeout=(
                            ATTACHMENT_INDEXING_TIMEOUT_SECONDS if remaining is None
                            else max(0.1, min(ATTACHMENT_INDEXING_TIMEOUT_SECONDS, remaining))
                        ),
                    )
                except Exception as e:  # noqa: BLE001  (a retired service too: the file stays in the prompt)
                    logger.warning("Vectorization of a chat turn file failed (%s)", type(e).__name__)
                # A long step: renew the busy marker and stop at once if it was lost (another turn may be running).
                renew = getattr(turn_config.diagnostics, "renew_marker", None)
                if callable(renew) and renew() is False:
                    raise ChatConversationBusyError()
                continue
            try:
                await loop.run_in_executor(
                    self._executor,
                    functools.partial(
                        PlaygroundMediaService.vectorize_uploaded_file,
                        app_id=agent.app_id,
                        agent_id=agent.agent_id,
                        session_id=session_id,
                        file_id=file_data["file_id"],
                        filename=file_data["filename"],
                        file_path=file_data.get("file_path"),
                        content=file_data["content"],
                        db=db,
                    ),
                )
            except Exception as e:
                logger.warning(f"Vectorization of {file_data.get('filename')} failed: {e}")
        if skipped_for_budget:
            logger.info("Chat: %d file(s) left in the prompt: the turn's indexing budget was used up", skipped_for_budget)

    def _select_message_files(
        self,
        agent: Agent,
        conversation: Any,
        processed_files: List[Dict],
        db: Optional[Session],
    ) -> List[Dict]:
        """Decide which attached documents go into the prompt in full.

        Files uploaded with this request, and every file for memory-less agents,
        are sent in full: the agent needs the whole document now (e.g. to
        extract every invoice line) and memory-less agents have no temp silo.
        Documents attached in an earlier request to a memory-enabled agent are
        already in the conversation's temp silo, so they are marked
        ``content_in_rag`` and only announced. If the conversation has no temp
        silo (e.g. the file was attached before the conversation existed),
        they are sent in full as well.
        """
        from services.playground_media_service import PlaygroundMediaService, is_vectorizable_file

        if not agent.has_memory:
            return processed_files
        rag_candidates = [
            f for f in processed_files
            if is_vectorizable_file(f.get("type"), f.get("filename"))
            and not f.get("uploaded_this_turn")
        ]
        session_id = getattr(conversation, "session_id", None)
        if not rag_candidates or not session_id or db is None:
            return processed_files

        try:
            has_temp_silo = bool(
                PlaygroundMediaService.get_temp_silo_ids_for_agent(
                    agent.app_id, agent.agent_id, session_id, db
                )
            )
        except Exception as e:
            logger.warning(f"Could not resolve temp silo for file context: {e}")
            has_temp_silo = False
        if not has_temp_silo:
            return processed_files

        rag_ids = {id(f) for f in rag_candidates}
        return [
            {**f, "content_in_rag": True} if id(f) in rag_ids else f
            for f in processed_files
        ]

    def _prepare_message_with_files(self, message: str, processed_files: List[Dict]) -> tuple:
        """
        Build enhanced message with file contents and separate image files.

        Returns:
            Tuple of (enhanced_message, image_files)
        """
        enhanced_message = message
        image_files = []

        if processed_files:
            app_config = get_app_config()
            tmp_base_folder = app_config['TMP_BASE_FOLDER']

            text_files_msg = ""
            for file_data in processed_files:
                if file_data.get('type') == 'image':
                    image_files.append(file_data)
                else:
                    safe_name = _safe_workspace_filename(file_data["filename"])
                    # Documents already indexed in the conversation's temp silo
                    # are announced (name + path) but retrieved via RAG.
                    content = (
                        _CONTENT_IN_RAG_NOTE
                        if file_data.get("content_in_rag")
                        else file_data['content']
                    )
                    text_files_msg += (
                        f"\n\n--- File: {file_data['filename']} "
                        f"(Sandbox path: input/{safe_name}) ---\n"
                        f"{content}\n"
                        f"--- End of {file_data['filename']} ---"
                    )

            if text_files_msg:
                enhanced_message += "\n\nFiles base folder is: " + tmp_base_folder
                enhanced_message += "\n\n[Attached files:]" + text_files_msg

        return enhanced_message, image_files

    def _save_generated_image(self, b64_data: str, working_dir: str, block_id: str = None) -> str:
        """Decode a base64 image and save it to working_dir. Returns a status string."""
        import base64
        import time
        try:
            output_dir = _ensure_local_workspace_layout(working_dir)["output"]
            safe_id = block_id[:48] if block_id else str(int(time.time()))
            filename = f"generated_image_{safe_id}.png"
            dest = os.path.join(output_dir, filename)
            with open(dest, "wb") as f:
                f.write(base64.b64decode(b64_data))
            logger.info("Saved generated image to %s", dest)
            return f"[Image saved: {filename}]"
        except Exception as exc:
            logger.error("Failed to save generated image: %s", exc)
            return "[Image generated but could not be saved]"

    @staticmethod
    def _generated_image(block: dict) -> Optional[tuple[str, str]]:
        """``(base64 data, stable id)`` of an image a model generated, else ``None`` (data may be empty).

        - ``image_generation_call`` (OpenAI/Azure): the id is the provider's block id.
        - ``image_url`` data URI (Gemini native generation): the id is a content hash, so a history
          reload recomputes the same id and resolves the file via ``_resolve_image_placeholders``.
        """
        block_type = block.get("type", "")
        if block_type == "image_generation_call":
            return block.get("result", ""), block.get("id", "")
        if block_type == "image_url":
            url = (block.get("image_url") or {}).get("url", "")
            if url.startswith("data:image/") and ";base64," in url:
                import base64
                import hashlib
                b64_data = url.split(";base64,", 1)[1]
                return b64_data, hashlib.sha256(base64.b64decode(b64_data)).hexdigest()[:16]
        return None

    def save_generated_images(self, blocks: Any, working_dir: Optional[str]) -> None:
        """Save the images a model generated in ``blocks`` to the output folder of ``working_dir``.

        ``sync_output_files`` registers them afterwards and ``_inject_file_markers`` appends them to the
        answer. Used by the streaming path, which only forwards text tokens.
        """
        if not working_dir or not isinstance(blocks, list):
            return
        for block in blocks:
            image = self._generated_image(block) if isinstance(block, dict) else None
            if image and image[0]:
                self._save_generated_image(image[0], working_dir, image[1])

    def _extract_content_blocks(self, blocks: list, working_dir: Optional[str] = None) -> str:
        """
        Extract a plain-text response from a multimodal content block list.

        Handles:
        - text blocks           → concatenated as-is
        - generated images      → saved to working_dir (see ``_generated_image``);
                                   sync_output_files will register the file afterwards
        - anything else         → silently ignored (tool call artefacts, etc.)
        """
        text_parts = []

        for block in blocks:
            if not isinstance(block, dict):
                continue
            if block.get("type", "") == "text":
                text = block.get("text", "").strip()
                if text:
                    text_parts.append(text)
                continue
            image = self._generated_image(block)
            if image:
                b64_data, block_id = image
                text_parts.append(
                    self._save_generated_image(b64_data, working_dir, block_id)
                    if b64_data and working_dir
                    else "[Image generated]"
                )

        return " ".join(text_parts) if text_parts else str(blocks)

    async def _execute_agent_async(
        self,
        fresh_agent: Agent,
        message: str,
        search_params: Dict = None,
        session_id_for_cache: str = None,
        user_context: Dict = None,
        image_files: List[Dict] = None,
        working_dir: Optional[str] = None,
        sandbox_handle: Any = None,
        sandbox_provider: Any = None,
        sandbox_session_key: Optional[str] = None,
        processed_files: List[Dict] = None,
        temp_silo_ids: Optional[List[int]] = None,
        resume: "GraphResume | None" = None,
        turn_config: Optional["ResolvedChatConfig"] = None,
        turn_outcome: Optional[TurnOutcome] = None,
        conversation_id: Optional[int] = None,
    ) -> Any:
        """Execute agent in FastAPI's event loop using shared checkpointer pool.

        ``resume`` answers a paused approval instead of sending ``message``; the thread
        must still be paused on that approval's interrupt.

        ``turn_config`` (internal chat agent only) is passed to ``create_agent`` and decides the
        model recorded in metrics and the LangSmith metadata. It requires ``session_id_for_cache``
        (``InternalChatSessionError`` otherwise, never a shared-thread fallback). When
        ``turn_outcome`` is given it receives ``assistant_message_id`` (see ``last_ai_message_id``) (``add_messages`` assigns ids, so it equals the id
        stored in the checkpoint).

        Returns:
            str for plain text responses, dict/Pydantic model for structured output (v1).
        """
        from tools.agentTools import create_agent, prepare_agent_config, build_human_message, compute_thread_id
        from tools.langsmith_config import (
            apply_tracing_to_config,
            build_tracing_config,
            resolve_langsmith_settings,
        )

        mcp_client = None
        # Metrics: sub-agents built as tools read current_event_id to link their
        # executions to this one. Copy so the caller's dict is not mutated.
        event_id = str(uuid.uuid4())
        user_context = {**(user_context or {}), 'current_event_id': event_id}
        if turn_outcome is not None:
            turn_outcome.execution_event_id = event_id
        # NOTE: a retired parent LLM raises from create_agent below, before the metrics block
        # that records SERVICE_RETIRED, so that case is not recorded here (the streaming path is).
        try:
            # Create the agent chain with all tools and capabilities
            agent_chain, mcp_client = await create_agent(
                fresh_agent,
                search_params,
                session_id_for_cache,
                user_context,
                working_dir,
                sandbox_handle=sandbox_handle,
                sandbox_provider=sandbox_provider,
                sandbox_session_key=sandbox_session_key,
                attached_files=processed_files,
                temp_silo_ids=temp_silo_ids,
                user_message=message,
                turn_config=turn_config,
                conversation_id=conversation_id,
            )

            # Prepare configuration
            config = prepare_agent_config(fresh_agent, chat_turn=turn_config is not None)

            # Add session-specific configuration if memory is enabled
            config["configurable"]["thread_id"] = compute_thread_id(
                fresh_agent, session_id_for_cache, require_session=turn_config is not None
            )
            if fresh_agent.has_memory and session_id_for_cache:
                logger.info(f"Using session-aware thread_id: {config['configurable']['thread_id']}")

            # Add the question to config
            config["configurable"]["question"] = message

            # Build the HumanMessage (handles text-only and multimodal images)
            message_payload = build_human_message(
                fresh_agent, message, image_files or [], user_context, chat_turn=turn_config is not None
            )

            # Attach LangSmith tracer + metadata when configured
            ls_settings = resolve_langsmith_settings(fresh_agent.app)
            if ls_settings:
                tracer, overrides = build_tracing_config(
                    ls_settings,
                    agent=fresh_agent,
                    user_context=user_context,
                    conversation_id=None,
                    session_id=session_id_for_cache,
                    **tracing_kwargs(turn_config),
                )
                apply_tracing_to_config(config, tracer, overrides)
                logger.info(
                    "LangSmith tracing ENABLED — project='%s' source='%s'",
                    ls_settings.project_name,
                    ls_settings.source,
                )

            metrics_collector = AgentMetricsCollector()
            config.setdefault("callbacks", []).append(metrics_collector)
            started_at = datetime.utcnow()
            status, error_code, error_message, result = "SUCCESS", None, None, None
            try:
                if resume is not None:
                    pause = await approvals.read_pause(agent_chain, config)
                    if pause is None or pause.interrupt_id != resume.interrupt_id:
                        raise approvals.ApprovalStaleError(
                            "This approval request no longer matches the conversation; it was not applied."
                        )
                notify_before_model(turn_config)  # Chat: the busy marker is renewed for the whole run
                async with asyncio.timeout(AGENT_RUN_TIMEOUT_SECONDS):
                    result = await self._ainvoke_with_checkpoint_recovery(
                        agent_chain, message_payload, config, fresh_agent, session_id_for_cache,
                        graph_input=resume.command if resume is not None else None,
                    )
            except RunPausedForApproval:
                raise
            except approvals.ApprovalError as exc:
                status, error_code, error_message = "ERROR", exc.code, str(exc)
                raise
            except asyncio.TimeoutError:
                status, error_code, error_message = "TIMEOUT", "TIMEOUT", "Execution timed out"
                raise
            except asyncio.CancelledError:
                status, error_code, error_message = "ERROR", "CancelledError", "Execution cancelled"
                raise
            except ServiceRetiredError as exc:
                status, error_code, error_message = "ERROR", "SERVICE_RETIRED", exc.message
                raise
            except GraphRecursionError as exc:
                if turn_config is None:
                    status, error_code = "ERROR", type(exc).__name__
                    error_message = str(exc)[:2000]
                    raise
                status, error_code, error_message = "ERROR", STEP_LIMIT_ERROR_CODE, STEP_LIMIT_MESSAGE
                raise  # mapped to ChatStepLimitError by the caller (it owns the turn context)
            except Exception as exc:
                status, error_code = "ERROR", type(exc).__name__
                # A Chat turn stores only the class chain + log correlation id (the text can echo the message).
                error_message = chat_failure_summary(exc) if turn_config is not None else str(exc)[:2000]
                raise
            finally:
                finished_at = datetime.utcnow()
                record_agent_execution(
                    event_id=event_id,
                    fresh_agent=fresh_agent,
                    user_context=user_context,
                    started_at=started_at,
                    finished_at=finished_at,
                    duration_ms=int((finished_at - started_at).total_seconds() * 1000),
                    status=status,
                    error_code=error_code,
                    error_message=error_message,
                    result=result if status == "SUCCESS" else None,
                    image_files=image_files or [],
                    message=message,
                    collector=metrics_collector,
                    ai_service_override=turn_config.metrics_service() if turn_config is not None else None,
                )

            if turn_outcome is not None and turn_config is not None:
                turn_outcome.assistant_message_id = last_ai_message_id(result, current_turn_only=True)

            # LangChain v1: structured output is in 'structured_response' key
            # when create_agent is called with response_format=pydantic_model
            if isinstance(result, dict) and "structured_response" in result:
                structured = result["structured_response"]
                if structured is not None:
                    return structured
            
            # Extract the response from the result messages
            if isinstance(result, dict) and "messages" in result and result["messages"] is not None:
                # Get the last AI message
                messages = result["messages"]
                for msg in reversed(messages):
                    if hasattr(msg, 'content') and msg.content:
                        content = msg.content
                        if isinstance(content, str):
                            return content
                        if isinstance(content, list):
                            return self._extract_content_blocks(content, working_dir)
                        return content
                # Fallback: return the last message content
                if messages:
                    return str(messages[-1].content) if hasattr(messages[-1], 'content') else str(messages[-1])
            
            # If result is a string, return it directly
            if isinstance(result, str):
                return result
                
            # Fallback: convert to string
            return str(result)
        finally:
            # As of langchain-mcp-adapters 0.1.0, MCP client doesn't need manual cleanup
            if mcp_client:
                logger.info("MCP client will be cleaned up automatically")
    
    async def _ainvoke_with_checkpoint_recovery(
        self, agent_chain, message_payload, config, fresh_agent, session_id_for_cache, graph_input=None,
    ):
        """Invoke the agent, retrying once from the prior checkpoint on an incomplete tool-call turn.

        Raises ``RunPausedForApproval`` when the run stops at a human-in-the-loop interrupt.
        """
        from langchain.agents.middleware import PIIDetectionError

        try:
            if graph_input is not None:
                # Resuming an approval: the pause itself is the expected state, never "corrupt".
                result = await agent_chain.ainvoke(graph_input, config=config)
            else:
                result = await agent_chain.ainvoke(
                    {"messages": [message_payload]},
                    config=config,
                )
        except PIIDetectionError as pii_exc:
            raise HTTPException(status_code=422, detail=pii_blocked_message(pii_exc)) from pii_exc
        except ServiceRetiredError:
            # A retired service is not a corrupt checkpoint: never recover, never re-log.
            raise
        except Exception as invoke_exc:
            from services.agent_cache_service import (
                CheckpointerCacheService,
                is_missing_tool_output_error,
            )

            if (
                graph_input is None
                and fresh_agent.has_memory
                and session_id_for_cache
                and is_missing_tool_output_error(invoke_exc)
            ):
                # Recover by forking from the last known-good checkpoint
                # instead of deleting the whole thread: adelete_thread
                # wipes the user's entire visible conversation history
                # (get_conversation_history reads the same checkpointer),
                # not just the broken step. Checkpoints are immutable and
                # ordered, so retrying with an earlier checkpoint_id set
                # simply forks history forward from there — nothing is
                # deleted.
                rollback_checkpoint_id = await CheckpointerCacheService.get_rollback_checkpoint_id(
                    fresh_agent.agent_id,
                    session_id_for_cache,
                )
                if rollback_checkpoint_id is None:
                    logger.warning(
                        "Incomplete tool-call checkpoint for agent %s session %s "
                        "has no earlier checkpoint to roll back to; failing the "
                        "turn instead of retrying",
                        fresh_agent.agent_id,
                        session_id_for_cache,
                    )
                    raise HTTPException(
                        status_code=502,
                        detail="Your last message could not be completed. Please resend it.",
                    ) from invoke_exc

                logger.warning(
                    "Detected incomplete tool-call checkpoint for agent %s "
                    "session %s; retrying turn from prior checkpoint %s "
                    "(no history deleted)",
                    fresh_agent.agent_id,
                    session_id_for_cache,
                    rollback_checkpoint_id,
                )
                config["configurable"]["checkpoint_id"] = rollback_checkpoint_id
                result = await agent_chain.ainvoke(
                    {"messages": [message_payload]},
                    config=config,
                )
            else:
                raise
        if isinstance(result, dict) and result.get("__interrupt__"):
            raise RunPausedForApproval(agent_chain, config)
        return result

    async def _save_uploaded_file(self, file: UploadFile) -> str:
        """Save uploaded file to temporary location"""
        import tempfile
        
        #TODO: we should move this to class initialization? It is repeated in many places.
        # Get TMP_BASE_FOLDER from config
        app_config = get_app_config()
        tmp_base_folder = app_config['TMP_BASE_FOLDER']
        uploads_dir = os.path.join(tmp_base_folder, "uploads")
        os.makedirs(uploads_dir, exist_ok=True)
        
        # Create temporary file in TMP_BASE_FOLDER/uploads
        suffix = os.path.splitext(file.filename)[1] if file.filename else ""
        content = await file.read()
        return await write_temp_file(content, suffix=suffix, dir=uploads_dir)
    
    def _update_request_count(self, agent: Agent, db: Session):
        """Update agent request count"""
        self.agent_execution_repo.update_agent_request_count(db, agent.agent_id) 
