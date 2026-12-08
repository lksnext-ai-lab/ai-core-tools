"""Remote A2A context continuity per (conversation, connection) (plan AD-11, FR-9, NFR-6).

* :class:`ContinuityStore` reads and writes ``a2a_connection_context`` through its OWN short sessions
  (``asyncio.to_thread``, bounded lock/statement timeouts, commit / rollback / close). It never shares the turn's
  session, so the blocking DB round trip never runs on the event loop and a failed best-effort write never
  poisons the turn.
* :func:`continuity_lock` serializes concurrent calls for the same key **inside one event loop** (the lock is an
  ``asyncio.Lock``, bound to the loop that first awaits it). The registry holds its locks weakly: an entry exists
  only while some caller holds (or awaits) the lock, so it cannot grow without bound. Across processes there is
  no lock: concurrent turns of the same non-Chat conversation on different workers overwrite each other's remote
  context (last writer wins, accepted; the upsert never violates a constraint). A write that hits the lock timeout is
  not followed by a clear, so it never erases the concurrent writer's row. A conversation's turn runs in one
  process, so parallel tool calls of a turn are ordered correctly.
* ``conversation_id`` and ``agent_id`` MUST come from the server-side turn context (the conversation resolved and
  authorized by the router/service, ``turn.root_agent_id``), never from model output or tool arguments. Every
  access is additionally tenant-scoped by ``agent_id`` (the conversation must belong to the agent, the connection
  to its App).
* Reads, writes and clears are best effort: failures log an outcome code and the exception class name only (no
  ids, no URLs) and the remote result is still returned to the caller. Remote ids that are not storable (over
  255 chars, NUL/control characters) are never written and the key is cleared instead of left stale.
* A caller cancelled while a write runs keeps waiting for that write to finish before the cancellation
  propagates, so a lock held around the call is never released while the write is still in flight.
* Reset: App Chat ``reset_conversation`` calls ``A2AConnectionContextRepository.delete_for_conversation`` in its
  own transaction; deleting a conversation, connection, agent or App relies on ``ON DELETE CASCADE``.
"""

from __future__ import annotations

import asyncio
import threading
import weakref
from collections.abc import Callable
from dataclasses import dataclass
from typing import TypeVar

from db.database import SessionLocal
from repositories.a2a_connection_context_repository import (
    A2AConnectionContextRepository,
)
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session
from utils.db_errors import is_lock_timeout
from utils.db_timeouts import set_local_timeouts
from utils.logger import get_logger

logger = get_logger(__name__)

T = TypeVar("T")

_LOCKS: weakref.WeakValueDictionary[tuple[int, int], asyncio.Lock] = (
    weakref.WeakValueDictionary()
)
_LOCKS_GUARD = threading.Lock()


@dataclass(frozen=True)
class ContinuityState:
    """What the remote agent last told us for this conversation and connection."""

    context_id: str
    pending_task_id: str | None = None


def continuity_lock(conversation_id: int, connection_id: int) -> asyncio.Lock:
    """The in-process lock of one (conversation, connection) key.

    Hold the returned object for the whole read-send-write sequence (``async with continuity_lock(...)``):
    the registry only keeps weak references, so the entry disappears once nobody holds the lock.
    Not shared across processes (cross-process: last writer wins).
    """
    key = (conversation_id, connection_id)
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = asyncio.Lock()
            _LOCKS[key] = lock
        return lock


_MAX_ID_CHARS = 255
_LOCK_TIMEOUT_MS = 2000
_STATEMENT_TIMEOUT_MS = 5000
# Post-cancel wait for an in-flight write: its statement timeout plus a margin, then give up and re-raise.
_CANCEL_WAIT_S = _STATEMENT_TIMEOUT_MS / 1000 + 5


def _storable_id(value: str | None) -> bool:
    """A remote id we are willing to persist: non-empty, at most 255 chars, no NUL / control characters."""
    return (
        isinstance(value, str)
        and 0 < len(value) <= _MAX_ID_CHARS
        and not any(ord(ch) < 32 or ord(ch) == 127 for ch in value)
    )


async def _run_to_completion(fn: Callable[..., T], *args: object) -> T:
    """Run ``fn`` in a thread; if the caller is cancelled, wait for it (bounded) and re-raise the cancel.

    The wait is capped at the statement timeout plus 5 s. A write that outlives the cap (a hung connection) is
    abandoned: in that rare case a lock held around the call may be released while the write is still running,
    so a following call for the same key could be overwritten by it (last writer wins).
    """
    task = asyncio.ensure_future(asyncio.to_thread(fn, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        deadline = asyncio.get_running_loop().time() + _CANCEL_WAIT_S
        while not task.done():
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                break
            try:
                await asyncio.wait({task}, timeout=remaining)
            except asyncio.CancelledError:  # NOSONAR - the original cancel is re-raised below, after the bounded wait
                continue  # cancelled again: the bounded wait still applies
        if task.done() and not task.cancelled():
            task.exception()  # retrieved: nobody else will look at it
        raise


class ContinuityStore:
    """Async facade over the context repository with one short session per operation."""

    def __init__(self, session_factory: Callable[[], Session] = SessionLocal) -> None:
        self._session_factory = session_factory

    async def get(
        self, agent_id: int, conversation_id: int, connection_id: int
    ) -> ContinuityState | None:
        """The stored state, or ``None`` when absent, not tenant-visible or the read failed (best effort)."""
        try:
            return await _run_to_completion(
                self._get_sync, agent_id, conversation_id, connection_id
            )
        except Exception as exc:  # noqa: BLE001 - best effort by contract
            logger.warning(
                "a2a.client.context outcome=read_failed error=%s", type(exc).__name__
            )
            return None

    async def save(
        self,
        agent_id: int,
        conversation_id: int,
        connection_id: int,
        context_id: str,
        pending_task_id: str | None = None,
        expected_session_id: str | None = None,
    ) -> bool:
        """Upsert the state (last writer wins). Returns ``False`` (logged, never raised) when it was not stored.

        ``expected_session_id`` (App Chat): the write only happens while the conversation still has that
        ``session_id``; a reset rotates it, so a stale turn writes nothing (``outcome=stale``, no clear: the
        reset already removed the rows). ``None`` (non-Chat conversations) skips the check.

        Unstorable ids (see module docstring) or a failed write clear the key (best effort) so a stale context
        is never reused.
        """
        if not _storable_id(context_id) or (
            pending_task_id is not None and not _storable_id(pending_task_id)
        ):
            logger.warning("a2a.client.context outcome=invalid_id")
            await self.clear(agent_id, conversation_id, connection_id)
            return False
        try:
            return await _run_to_completion(
                self._save_sync,
                agent_id,
                conversation_id,
                connection_id,
                context_id,
                pending_task_id,
                expected_session_id,
            )
        except Exception as exc:  # noqa: BLE001 - best effort by contract
            logger.warning(
                "a2a.client.context outcome=write_failed error=%s", type(exc).__name__
            )
            # A lock timeout means another writer holds the row (last writer wins): do not fight it by clearing.
            if not (isinstance(exc, DBAPIError) and is_lock_timeout(exc)):
                await self.clear(agent_id, conversation_id, connection_id)
            return False

    async def clear(
        self, agent_id: int, conversation_id: int, connection_id: int
    ) -> bool:
        """Delete the state of one key (tenant-scoped). Returns ``False`` (logged, never raised) on failure."""
        try:
            await _run_to_completion(
                self._clear_sync, agent_id, conversation_id, connection_id
            )
            return True
        except Exception as exc:  # noqa: BLE001 - best effort by contract
            logger.warning(
                "a2a.client.context outcome=clear_failed error=%s", type(exc).__name__
            )
            return False

    def _session(self) -> Session:
        db = self._session_factory()
        try:
            set_local_timeouts(db, _LOCK_TIMEOUT_MS, _STATEMENT_TIMEOUT_MS)
        except BaseException:
            db.close()
            raise
        return db

    def _get_sync(
        self, agent_id: int, conversation_id: int, connection_id: int
    ) -> ContinuityState | None:
        db = self._session()
        try:
            row = A2AConnectionContextRepository.get_for_agent(
                db, conversation_id, connection_id, agent_id
            )
            if row is None:
                return None
            return ContinuityState(row.remote_context_id, row.pending_task_id)
        finally:
            db.close()

    def _save_sync(
        self,
        agent_id: int,
        conversation_id: int,
        connection_id: int,
        context_id: str,
        pending_task_id: str | None,
        expected_session_id: str | None = None,
    ) -> bool:
        db = self._session()
        try:
            stored = A2AConnectionContextRepository.upsert(
                db,
                agent_id,
                conversation_id,
                connection_id,
                context_id,
                pending_task_id,
                expected_session_id,
            )
            db.commit()
            return stored
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def _clear_sync(
        self, agent_id: int, conversation_id: int, connection_id: int
    ) -> None:
        db = self._session()
        try:
            A2AConnectionContextRepository.delete_for_agent(
                db, agent_id, conversation_id, connection_id
            )
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()
