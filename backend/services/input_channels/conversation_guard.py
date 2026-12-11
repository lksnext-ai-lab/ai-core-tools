"""Session advisory lock per external conversation (AD-8, defence in depth behind the partitioned DBOS queue).

``conversation_guard`` holds ``pg_try_advisory_lock`` on ONE dedicated connection (checked out of the guard's own
pool in AUTOCOMMIT, so it is never idle in a transaction) for the whole block. Only the HOLDER keeps a connection:
a waiter checks one out per poll, tries the lock and, when it does not get it, returns the connection to the pool
(it holds no lock, so returning it is safe) and sleeps. PostgreSQL drops the lock if the process dies (the
connection closes). Blocking calls run in ``asyncio.to_thread`` and are uninterruptible once started: a
cancellation arriving during one waits for it, so a connection is never used by two threads, and the release in
``finally`` always runs. Such a call is short in the normal case, but its worst case is bounded by pool wait
(``GUARD_POOL_TIMEOUT_S``, 5 s) + connect (``connect_timeout`` 5 s) + pre-ping, i.e. about 10 s; a cancellation can
therefore be delayed by up to that long. A failed unlock invalidates the connection so a lock-holding connection
never goes back to the pool.

The session form (not ``db.advisory_lock.try_advisory_lock``, which is transaction-scoped) is required: the lock
must outlive any transaction of the turn. Calls use ``select(func.pg_...)``, no raw SQL.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from typing import Any, TypeVar

from db.advisory_lock import derive_lock_key
from db.database import DATABASE_URL, DB_POOL_RECYCLE
from services.input_channels.runtime_errors import (
    FixedMessageError,
    GuardUnavailableError,
)
from sqlalchemy import create_engine, func, select
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from utils.input_channels_config import get_input_channels_config
from utils.logger import get_logger

logger = get_logger(__name__)

T = TypeVar("T")
_KEY_PREFIX = "ic-conv\x1f"

GUARD_APPLICATION_NAME = "mattin-input-channel-guard"
GUARD_POOL_TIMEOUT_S = 5
GUARD_MAX_OVERFLOW = 2

_guard_engine: Engine | None = None
_guard_closed = (
    False  # set by a final dispose (shutdown): a late turn must not recreate the pool
)
_guard_engine_lock = threading.Lock()


def get_guard_engine() -> Engine:
    """The process-wide engine that only the guard uses (created lazily, same URL as ``db.database.engine``).

    Pool = ``INPUT_CHANNELS_MAX_CONCURRENT_TURNS`` (+ a small overflow): a process runs at most that many turn
    workflows and each holds (or waits with) exactly one guard connection, so the pool covers them; polling waiters
    and holders share it. A saturated pool fails fast (``pool_timeout``) as :class:`GuardUnavailableError` (retryable; not a busy conversation).
    Being separate, the guard can never take connections from (nor be starved by) the HTTP pool; its connections
    count in the per-process budget (``tests/unit/db/test_connection_budget.py``, step_019).
    """
    global _guard_engine
    with _guard_engine_lock:
        if _guard_closed:
            raise GuardUnavailableError
        if _guard_engine is None:
            postgres = not DATABASE_URL.startswith("sqlite")
            _guard_engine = create_engine(
                DATABASE_URL,
                pool_size=get_input_channels_config().max_concurrent_turns,
                max_overflow=GUARD_MAX_OVERFLOW,
                pool_timeout=GUARD_POOL_TIMEOUT_S,
                pool_pre_ping=True,
                pool_recycle=DB_POOL_RECYCLE,
                echo=False,
                connect_args={
                    "application_name": GUARD_APPLICATION_NAME,
                    "connect_timeout": 5,
                    "keepalives": 1,
                    "keepalives_idle": 30,
                    "keepalives_interval": 10,
                    "keepalives_count": 3,
                    "tcp_user_timeout": 30000,
                }
                if postgres
                else {},
            )
        return _guard_engine


def dispose_guard_engine(*, final: bool = False) -> None:
    """Close the guard's pool (tests: the next guard creates a new engine).

    With ``final=True`` (application shutdown) no engine is created any more until :func:`reopen_guard_engine`:
    a turn still running then gets :class:`GuardUnavailableError` instead of lazily rebuilding the pool.
    """
    global _guard_engine, _guard_closed
    with _guard_engine_lock:
        engine, _guard_engine = _guard_engine, None
        if final:
            _guard_closed = True
    if engine is not None:
        engine.dispose()


def reopen_guard_engine() -> None:
    """Allow engines again (application startup, after a final dispose of a previous lifespan); also lets the
    turn workflows run again."""
    global _guard_closed
    from services.input_channels import turn_flow

    turn_flow.reset_draining()
    with _guard_engine_lock:
        _guard_closed = False


class ConversationBusyTimeout(FixedMessageError):
    """The conversation lock was not obtained within ``wait_s``. The message is fixed."""

    def __init__(self) -> None:
        super().__init__("input channel conversation is busy")


def guard_key(conversation_key_hash: str) -> int:
    """Stable signed 64-bit advisory-lock key of a conversation (blake2b-8 of ``b"ic-conv\\x1f" + hash``)."""
    return derive_lock_key(_KEY_PREFIX + conversation_key_hash)


async def _uninterruptible(
    fn: Callable[..., T], *args: Any, discard: Callable[[T], None] | None = None
) -> T:
    """Run a blocking call in a thread; a cancellation waits for it to finish and is re-raised afterwards.

    ``discard`` receives the result of a call that completed but whose result is lost to the cancellation."""
    task = asyncio.ensure_future(asyncio.to_thread(fn, *args))
    cancelled = False
    while True:
        try:
            result = await asyncio.shield(task)
            break
        except asyncio.CancelledError:
            cancelled = True
            if task.done():
                break
    if cancelled:
        failure = (
            None if task.cancelled() else task.exception()
        )  # always retrieved: no "never retrieved" noise
        if failure is not None:
            logger.warning(
                "Input channel guard call failed while cancelled: %s",
                type(failure).__name__,
            )
        elif discard is not None and not task.cancelled():
            discard(task.result())
        raise asyncio.CancelledError
    return result


def _acquire(key: int) -> Connection | None:
    """Check out a connection and try the lock: the connection holding it, or ``None`` (connection returned)."""
    conn = get_guard_engine().connect().execution_options(isolation_level="AUTOCOMMIT")
    try:
        if bool(conn.execute(select(func.pg_try_advisory_lock(key))).scalar()):
            return conn
    except BaseException:
        # The attempt may or may not have taken the lock: dropping the session settles it either way.
        with suppress(Exception):
            conn.invalidate()
        conn.close()
        raise
    conn.close()
    return None


def _discard_acquired(key: int) -> Callable[[Connection | None], None]:
    """For a cancelled attempt that did take the lock: unlock and close so it never leaks."""

    def discard(conn: Connection | None) -> None:
        if conn is not None:
            _release(conn, key, True)

    return discard


def _release(conn: Connection, key: int, locked: bool) -> None:
    """Unlock and close; on any failure the connection is invalidated (dropping the session drops the lock)."""
    try:
        if locked and not conn.execute(select(func.pg_advisory_unlock(key))).scalar():
            conn.invalidate()
    except Exception as exc:  # noqa: BLE001 - the connection may be dead (process/connection killed)
        logger.warning("Input channel guard unlock failed: %s", type(exc).__name__)
        with suppress(Exception):
            conn.invalidate()
    finally:
        with suppress(Exception):
            conn.close()


@asynccontextmanager
async def conversation_guard(
    conversation_key_hash: str, *, wait_s: float, poll_s: float = 1.0
) -> AsyncIterator[None]:
    """Hold the conversation's advisory lock for the block; waits up to ``wait_s`` polling every ``poll_s``.

    Raises:
        ConversationBusyTimeout: the lock was not obtained in time (nothing is held).
        GuardUnavailableError: the guard's connection pool is exhausted (retryable; not a busy conversation).
    """
    key = guard_key(conversation_key_hash)
    deadline = time.monotonic() + wait_s
    conn: Connection | None = None
    try:
        while True:
            try:
                conn = await _uninterruptible(
                    _acquire, key, discard=_discard_acquired(key)
                )
            except PoolTimeoutError:
                logger.warning("Input channel guard pool exhausted")
                raise GuardUnavailableError from None
            except SQLAlchemyError as exc:
                logger.warning("Input channel guard failed: %s", type(exc).__name__)
                unavailable = True
            else:
                unavailable = False
            if unavailable:
                raise GuardUnavailableError
            if conn is not None:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ConversationBusyTimeout
            await asyncio.sleep(min(poll_s, remaining))
        yield
    finally:
        if conn is not None:
            await _uninterruptible(_release, conn, key, True)
