"""Bulkheads of repository uploads and deletes. The limits are per backend process.

An upload saves and indexes its files inside the request, and a delete removes vectors: both take
connections besides the request's own, for as long as the embedding provider or the vector store takes. More
of them than the pool can serve would all fail, leaving files not indexed or vectors of deleted documents.

Routes use them through ``routers/controls/upload_bulkhead.py``; an agent saving a file takes an upload slot
itself. Waiting happens on the event loop, holding neither a worker thread nor a database connection.
"""

import asyncio
import threading
import time
from collections import Counter
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import config
from fastapi import HTTPException, status
from sqlalchemy.orm import Session
from utils.logger import get_logger

logger = get_logger(__name__)

UPLOADS_BUSY_MSG = "Too many uploads are being processed. Try again in a moment"
DELETIONS_BUSY_MSG = "Too many deletions are being processed. Try again in a moment"
WAIT_SECONDS = config.REPOSITORY_UPLOAD_WAIT_SECONDS
_POLL_SECONDS = 0.1
_RETRY_AFTER_SECONDS = 10


class Bulkhead:
    """The slots of one kind of operation, with an optional share per app and a bounded queue."""

    def __init__(
        self,
        busy_message: str,
        slots: int,
        *,
        per_app: int | None = None,
        max_waiting: int | None = None,
    ) -> None:
        self._busy_message = busy_message
        self._slots = slots
        self._per_app = per_app
        self._max_waiting = max_waiting
        # A thread lock and polling, not asyncio primitives: those are tied to one event loop.
        self._lock = threading.Lock()
        self._held: Counter[int] = Counter()  # app_id -> slots taken
        self._queued: Counter[int] = Counter()  # app_id -> waiting with a per-app limit
        self.waiting = 0

    @property
    def in_use(self) -> int:
        return sum(self._held.values())

    def queued(self, app_id: int) -> int:
        """How many callers of ``app_id`` with a per-app limit are waiting."""
        return self._queued[app_id]

    @asynccontextmanager
    async def slot(self, app_id: int, db: Session, *, max_waiting_per_app: int | None = None) -> AsyncIterator[None]:
        """Hold a slot for a request of ``app_id``, waiting up to ``WAIT_SECONDS`` for one.

        Commits ``db`` first, so no connection is held while waiting. ``max_waiting_per_app`` also limits how many
        callers of the app that pass it may be waiting, so that they cannot fill the queue every app shares.

        Raises:
            HTTPException: 503 with ``Retry-After`` if the queue is full or no slot became free in time.
        """
        await asyncio.to_thread(db.commit)
        if not self.try_take(app_id):
            await self._wait_for_one(app_id, max_waiting_per_app)
        try:
            yield
        finally:
            self.give_back(app_id)

    def try_take(self, app_id: int) -> int:
        """Take a slot without waiting. Returns the slots now taken, this one included, or 0 if none was free.

        Whoever takes one calls :meth:`give_back`.
        """
        with self._lock:
            if self.in_use >= self._slots or (self._per_app is not None and self._held[app_id] >= self._per_app):
                return 0
            self._held[app_id] += 1
            return self.in_use

    def give_back(self, app_id: int) -> None:
        """Free a slot of ``app_id``. Any thread may call it."""
        with self._lock:
            self._held[app_id] -= 1
            if not self._held[app_id]:
                del self._held[app_id]

    async def _wait_for_one(self, app_id: int, max_waiting_per_app: int | None) -> None:
        with self._lock:
            if self._max_waiting is not None and self.waiting >= self._max_waiting:
                raise self._refusal("too many requests are already waiting")
            if max_waiting_per_app is not None and self._queued[app_id] >= max_waiting_per_app:
                raise self._refusal("too many requests of the app are already waiting")
            self.waiting += 1
            if max_waiting_per_app is not None:
                self._queued[app_id] += 1
        try:
            deadline = time.monotonic() + WAIT_SECONDS
            while not self.try_take(app_id):
                if time.monotonic() >= deadline:
                    raise self._refusal("no slot became free in time")
                await asyncio.sleep(_POLL_SECONDS)
        finally:
            with self._lock:
                self.waiting -= 1
                if max_waiting_per_app is not None:
                    self._queued[app_id] -= 1

    def _refusal(self, reason: str) -> HTTPException:
        logger.warning(f"Refusing a request: {reason}. {self._busy_message}")
        return HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=self._busy_message,
            headers={"Retry-After": str(_RETRY_AFTER_SECONDS)},
        )


UPLOADS = Bulkhead(
    UPLOADS_BUSY_MSG,
    config.REPOSITORY_UPLOAD_MAX_CONCURRENCY,
    per_app=config.REPOSITORY_UPLOAD_MAX_CONCURRENCY_PER_APP,
    max_waiting=config.REPOSITORY_UPLOAD_MAX_WAITING,
)
# Indexing jobs of files agents saved, running or queued for a thread. It is only taken without waiting.
INDEXING = Bulkhead(
    "Too many files are being indexed",
    config.REPOSITORY_UPLOAD_MAX_CONCURRENCY + config.REPOSITORY_UPLOAD_MAX_WAITING,
    per_app=config.REPOSITORY_UPLOAD_MAX_CONCURRENCY_PER_APP,
)
# No queue limit: deleting many documents at once is normal use, and each waits its turn.
DELETIONS = Bulkhead(
    DELETIONS_BUSY_MSG,
    config.REPOSITORY_DELETE_MAX_CONCURRENCY,
    per_app=max(1, config.REPOSITORY_DELETE_MAX_CONCURRENCY // 2),
)
