"""Bulkheads of repository uploads and deletes. The limits are per backend process.

An upload saves and indexes its files inside the request, and a delete removes vectors: both take
connections besides the request's own, for as long as the embedding provider or the vector store takes. More
of them than the pool can serve would all fail, leaving files not indexed or vectors of deleted documents.

Declare ``UPLOAD_SLOT`` or ``DELETE_SLOT`` in a route's ``dependencies``, after the dependencies that check
access: only who may make the request waits or takes a slot. Waiting happens on the event loop, holding
neither a worker thread nor a database connection, and the slot is free again when the handler returns,
before the response is sent.
"""

import asyncio
import threading
import time
from collections import Counter
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated

import config
from db.database import get_db
from fastapi import Depends, HTTPException, status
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
        self.waiting = 0

    @property
    def in_use(self) -> int:
        return sum(self._held.values())

    @asynccontextmanager
    async def slot(self, app_id: int, db: Session) -> AsyncIterator[None]:
        """Hold a slot for a request of ``app_id``, waiting up to ``WAIT_SECONDS`` for one.

        Commits ``db`` first, so no connection is held while waiting.

        Raises:
            HTTPException: 503 with ``Retry-After`` if the queue is full or no slot became free in time.
        """
        await asyncio.to_thread(db.commit)
        if not self._take(app_id):
            await self._wait_for_one(app_id)
        try:
            yield
        finally:
            self._give_back(app_id)

    def _take(self, app_id: int) -> bool:
        with self._lock:
            if self.in_use >= self._slots or (self._per_app is not None and self._held[app_id] >= self._per_app):
                return False
            self._held[app_id] += 1
            return True

    def _give_back(self, app_id: int) -> None:
        with self._lock:
            self._held[app_id] -= 1
            if not self._held[app_id]:
                del self._held[app_id]

    async def _wait_for_one(self, app_id: int) -> None:
        with self._lock:
            if self._max_waiting is not None and self.waiting >= self._max_waiting:
                raise self._refusal("too many requests are already waiting")
            self.waiting += 1
        try:
            deadline = time.monotonic() + WAIT_SECONDS
            while not self._take(app_id):
                if time.monotonic() >= deadline:
                    raise self._refusal("no slot became free in time")
                await asyncio.sleep(_POLL_SECONDS)
        finally:
            with self._lock:
                self.waiting -= 1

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
# No queue limit: deleting many documents at once is normal use, and each waits its turn.
DELETIONS = Bulkhead(
    DELETIONS_BUSY_MSG,
    config.REPOSITORY_DELETE_MAX_CONCURRENCY,
    per_app=max(1, config.REPOSITORY_DELETE_MAX_CONCURRENCY // 2),
)


async def _upload_slot(app_id: int, db: Annotated[Session, Depends(get_db)]) -> AsyncIterator[None]:
    async with UPLOADS.slot(app_id, db):
        yield


async def _delete_slot(app_id: int, db: Annotated[Session, Depends(get_db)]) -> AsyncIterator[None]:
    async with DELETIONS.slot(app_id, db):
        yield


UPLOAD_SLOT = Depends(_upload_slot, scope="function")
DELETE_SLOT = Depends(_delete_slot, scope="function")
