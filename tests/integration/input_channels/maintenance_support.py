"""Helpers of the maintenance tests: committed events with chosen times, and doubles of the DBOS side."""

from __future__ import annotations

import asyncio
import dataclasses
import uuid
from datetime import UTC, datetime, timedelta

from db.database import SessionLocal
from repositories.input_channel_runtime_repository import (
    InputChannelRuntimeRepository as Repo,
)
from services.input_channels.hashing import conversation_key_hash
from services.input_channels.maintenance import run_maintenance
from services.input_channels.maintenance_workflows import WorkflowOps, WorkflowState
from services.input_channels.workflow_port import workflow_id_for
from utils.input_channels_config import get_input_channels_config

from tests.integration.input_channels.runtime_support import EXT, SECRET_TEXT, row

NOW = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
OPEN = ("queued", "running", "replying")
TERMINAL = ("replied", "failed", "unknown", "discarded", "cancelled")


def ago(**delta) -> datetime:
    return NOW - timedelta(**delta)


def put(
    ids,
    status: str,
    *,
    received_at: datetime,
    channel: str = "a",
    ext: str = EXT,
    enqueued_at: datetime | None = None,
    started_at: datetime | None = None,
    finished_at: datetime | None = None,
    action: str = "run_agent",
    notice_key: str | None = None,
) -> int:
    """Insert one committed event of the channel's conversation ``ext`` and return its id."""
    s = SessionLocal()
    try:
        thread = Repo.get_or_lock_thread(s, ids[channel], conversation_key_hash(ids[channel], ext))
        is_open = status in OPEN
        event_id = Repo.insert_event_if_absent(
            s,
            input_channel_id=ids[channel],
            thread_id=thread.id,
            event_key_hash=uuid.uuid4().hex * 2,
            action=action,
            notice_key=notice_key,
            status=status,
            pending_text=SECRET_TEXT if is_open and action == "run_agent" else None,
            pending_reply=["reply " + SECRET_TEXT] if status in ("running", "replying") else None,
            reply_ref={"activity": "x"} if status == "replying" else None,
            conversation_kind="group",
            correlation_id="c" * 16,
            received_at=received_at,
            enqueued_at=enqueued_at,
            started_at=started_at,
            finished_at=None if is_open else (finished_at or received_at),
        )
        s.commit()
        return event_id
    finally:
        s.close()


def wid(event_id: int) -> str:
    ev = row(event_id)
    return workflow_id_for(ev.input_channel_id, ev.event_key_hash)


def exists(event_id: int) -> bool:
    s = SessionLocal()
    try:
        from models.input_channel_runtime import InputChannelEvent

        return s.get(InputChannelEvent, event_id) is not None
    finally:
        s.close()


class Ops:
    """Doubles of the DBOS operations: ``states`` maps workflow id -> status, calls are recorded."""

    def __init__(self) -> None:
        self.states: dict[str, WorkflowState] = {}
        self.cancelled: list[str] = []
        self.retention_calls: list[tuple[datetime, int]] = []
        self.retention_result = 0
        self.lookup_error: Exception | None = None
        self.looked_up: list[str] = []

    def set(
        self,
        event_id: int,
        status: str,
        deadline_epoch_ms: int | None = None,
        created_at_ms: int | None = None,
        app_version: str | None = None,
    ) -> None:
        self.states[wid(event_id)] = WorkflowState(status, deadline_epoch_ms, created_at_ms, app_version)

    async def _lookup(self, ids):
        if self.lookup_error is not None:
            raise self.lookup_error
        self.looked_up.extend(ids)
        return {i: self.states[i] for i in ids if i in self.states}

    async def _cancel(self, workflow_id):
        self.cancelled.append(workflow_id)

    async def _retention(self, before, limit):
        self.retention_calls.append((before, limit))
        return self.retention_result

    @property
    def ops(self) -> WorkflowOps:
        return WorkflowOps(self._lookup, self._cancel, self._retention)


class RecordingEnqueuer:
    def __init__(self, delay: float = 0.0) -> None:
        self.calls: list[dict] = []
        self.fail = False
        self.delay = delay

    def __call__(self, **kwargs) -> str:
        import time

        if self.delay:
            time.sleep(self.delay)
        if self.fail:
            raise RuntimeError("enqueue exploded with text " + SECRET_TEXT)
        self.calls.append(kwargs)
        return workflow_id_for(kwargs["channel_id"], kwargs["event_key_hash"])


def cfg(**over):
    return dataclasses.replace(get_input_channels_config(), **{"enabled": True, **over})


def sweep(ops: Ops | None = None, enqueuer=None, *, now: datetime = NOW, **over):
    """``run_maintenance`` at ``NOW`` with the doubles (synchronously)."""
    return asyncio.run(
        run_maintenance(
            now,
            cfg=cfg(**over),
            enqueuer=enqueuer or RecordingEnqueuer(),
            workflow_ops=(ops or Ops()).ops,
            workflow_timeout_s=3600.0,
        )
    )
