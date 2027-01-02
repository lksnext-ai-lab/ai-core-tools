"""Route dependencies of the bulkheads of repository uploads and deletes (``services/bulkheads.py``).

Declare ``UPLOAD_SLOT`` or ``DELETE_SLOT`` in a route's ``dependencies``, after the dependencies that check
access: only who may make the request waits or takes a slot. The slot is free again when the handler returns,
before the response is sent.
"""

from collections.abc import AsyncIterator
from typing import Annotated

from db.database import get_db
from fastapi import Depends
from services import bulkheads
from sqlalchemy.orm import Session


async def _upload_slot(app_id: int, db: Annotated[Session, Depends(get_db)]) -> AsyncIterator[None]:
    async with bulkheads.UPLOADS.slot(app_id, db):
        yield


async def _delete_slot(app_id: int, db: Annotated[Session, Depends(get_db)]) -> AsyncIterator[None]:
    async with bulkheads.DELETIONS.slot(app_id, db):
        yield


UPLOAD_SLOT = Depends(_upload_slot, scope="function")
DELETE_SLOT = Depends(_delete_slot, scope="function")
