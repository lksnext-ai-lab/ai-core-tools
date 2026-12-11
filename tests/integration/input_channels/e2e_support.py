"""Helpers shared by the end-to-end tests of the input channels (step_021).

The e2e tests run the real ``main.app`` webhook, PostgreSQL, a real DBOS runtime (``flow`` fixture of
``dbos_flow_support``) and the simulated Microsoft side (``tests/support/connectors/teams_bot_fakes.py``, reached
through the ``hook`` / ``server`` / ``agent`` fixtures). This module only adds payload builders, the internal-API
auth, and the table scanners; everything else is reused from the earlier steps.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Any
from urllib.parse import quote

from db.database import SessionLocal
from models.app_collaborator import (
    AppCollaborator,
    CollaborationRole,
    CollaborationStatus,
)
from models.conversation import Conversation
from models.input_channel import InputChannel
from models.input_channel_runtime import (
    InputChannelConversationLink,
    InputChannelEvent,
    InputChannelThread,
)
from models.user import User
from sqlalchemy import inspect as sa_inspect
from sqlalchemy import select
from utils.local_auth_tokens import mint_access_token

from tests.integration.input_channels.dbos_flow_support import serialized_text_of
from tests.integration.input_channels.webhook_support import Hook
from tests.support.connectors import teams_bot_fakes as tb

BOT_ID = "28:bot-0123456789"
GROUP = "groupChat"
CHANNEL = "channel"
PERSONAL = "personal"


def unique(label: str) -> str:
    """A string that appears nowhere else (privacy needles must be unique)."""
    return f"{label}-{uuid.uuid4().hex[:16]}"


def activity(
    hook: Hook,
    text: str,
    *,
    kind: str = PERSONAL,
    conversation: str | None = None,
    name: str = "Ana Pérez",
    aad: str | None = None,
    sender_id: str | None = None,
    activity_id: str | None = None,
    service_url: str = tb.SERVICE_URL,
    tenant: str = tb.TENANT_ID,
) -> dict[str, Any]:
    """A Teams activity of ``kind`` (``personal`` / ``groupChat`` / ``channel``); shared kinds mention the bot."""
    over: dict[str, Any] = {"text": text, "service_url": service_url, "tenant": tenant}
    if conversation is not None:
        over["conversation"] = conversation
    if activity_id is not None:
        over["activity_id"] = activity_id
    payload = hook.message(**over)
    payload["conversation"]["conversationType"] = kind
    payload["from"] = {
        "id": sender_id or "29:sender-0123456789",
        "aadObjectId": aad or "aad-object-0123456789",
        "name": name,
    }
    if kind != PERSONAL:
        payload["text"] = f"<at>Bot</at> {text}"
        payload["entities"] = [
            {
                "type": "mention",
                "mentioned": {"id": BOT_ID, "name": "Bot"},
                "text": "<at>Bot</at>",
            }
        ]
    return payload


def send(hook: Hook, payload: dict[str, Any], *, token: str | None = None) -> int:
    """POST ``payload`` to the webhook (200 expected); the id of the one new event."""
    before = {e.id for e in hook.events()}
    response = hook.post(payload, token=token)
    assert response.status_code == 200, response.status_code
    (new,) = [e for e in hook.events() if e.id not in before]
    return new.id


def conversations_of(channel_id: int) -> list[Conversation]:
    """The conversations the channel created (committed rows, detached)."""
    s = SessionLocal()
    try:
        rows = list(
            s.execute(
                select(Conversation)
                .where(Conversation.input_channel_id == channel_id)
                .order_by(Conversation.conversation_id)
            ).scalars()
        )
        s.expunge_all()
        return rows
    finally:
        s.close()


# ------------------------------------------------------------------ internal API auth


def owner_headers_of(hook: Hook) -> dict[str, str]:
    """Bearer headers of the App owner of ``hook`` (a committed OWNER collaborator row; removed with the App)."""
    s = SessionLocal()
    try:
        user_id, app_id = hook.ids["user"], hook.ids["app"]
        s.add(
            AppCollaborator(
                app_id=app_id,
                user_id=user_id,
                role=CollaborationRole.OWNER,
                invited_by=user_id,
                status=CollaborationStatus.ACCEPTED,
                accepted_at=datetime.now(),
            )
        )
        s.commit()
        user = s.get(User, user_id)
        token, _ = mint_access_token(user.user_id, user.email, user.name)
    finally:
        s.close()
    return {"Authorization": f"Bearer {token}"}


def remove_collaborators(app_id: int) -> None:
    s = SessionLocal()
    try:
        s.query(AppCollaborator).filter(AppCollaborator.app_id == app_id).delete()
        s.commit()
    finally:
        s.close()


# ------------------------------------------------------------------ scanners


def columns_of(obj: Any, skip: frozenset[str] = frozenset()) -> dict[str, Any]:
    return {
        attr.key: getattr(obj, attr.key)
        for attr in sa_inspect(obj).mapper.column_attrs
        if attr.key not in skip
    }


def channel_state_rows(channel_id: int) -> list[dict[str, Any]]:
    """Every column of the runtime tables of a channel, as dicts keyed ``table.column``.

    ``input_channel`` itself is read without its configuration (``public_config`` / ``credentials`` legitimately hold
    the tenant and the secret): what is scanned is its status columns (last event / reply / error, warning).
    """
    s = SessionLocal()
    try:
        records: list[dict[str, Any]] = []
        channel = s.get(InputChannel, channel_id)
        if channel is not None:
            records.append(
                {
                    f"input_channel.{k}": v
                    for k, v in columns_of(
                        channel, frozenset({"public_config", "credentials"})
                    ).items()
                }
            )
        for model, name in (
            (InputChannelEvent, "input_channel_event"),
            (InputChannelThread, "input_channel_thread"),
            (InputChannelConversationLink, "input_channel_conversation_link"),
        ):
            for obj in s.execute(
                select(model).where(model.input_channel_id == channel_id)
            ).scalars():
                records.append({f"{name}.{k}": v for k, v in columns_of(obj).items()})
        for conv in s.execute(
            select(Conversation).where(Conversation.input_channel_id == channel_id)
        ).scalars():
            records.append({f"conversation.{k}": v for k, v in columns_of(conv).items()})
        return records
    finally:
        s.close()


def needles_in(rows: list[dict[str, Any]], needles: tuple[str, ...]) -> list[tuple[str, str]]:
    """``(column, needle)`` for every needle found in any column value (JSON, text, bytes or base64 content)."""
    found: list[tuple[str, str]] = []
    for record in rows:
        for column, value in record.items():
            blob = serialized_text_of(value)
            found.extend((column, n) for n in needles if n in blob)
    return found


def needles_in_text(blob: str, needles: tuple[str, ...]) -> list[str]:
    return [n for n in needles if n in blob]


def event_rows(channel_id: int) -> list[InputChannelEvent]:
    s = SessionLocal()
    try:
        rows = list(
            s.execute(
                select(InputChannelEvent)
                .where(InputChannelEvent.input_channel_id == channel_id)
                .order_by(InputChannelEvent.id)
            ).scalars()
        )
        s.expunge_all()
        return rows
    finally:
        s.close()


_STANDARD_RECORD_KEYS = frozenset(
    logging.LogRecord("x", logging.INFO, "x", 0, "", None, None).__dict__
) | {"message", "asctime", "taskName"}


def variants(needle: str) -> tuple[str, ...]:
    """The needle as it may be stored: plain and percent-encoded."""
    return (needle, quote(needle, safe=""))


@contextmanager
def capture_debug_logs() -> Iterator[list[str]]:
    """Every record of every logger at DEBUG (``Logger.callHandlers``: non-propagating, late-created loggers and
    exception tracebacks included), rendered with the default formatter, so a message or its traceback is visible.

    Only the SQLAlchemy engine records below WARNING are skipped: at INFO/DEBUG they echo statement parameters, which
    is what an operator turns on deliberately (a platform-level ``hide_parameters`` is a tracked follow-up), not what
    this code logs. ``extra=`` fields of a record (``record.__dict__``) are rendered too, so a value passed as an
    extra cannot hide from the scan. Levels and ``logging.disable`` are restored afterwards.
    """
    lines: list[str] = []
    root = logging.getLogger()
    manager = logging.root.manager
    loggers = [root] + [
        lg for lg in manager.loggerDict.values() if isinstance(lg, logging.Logger)
    ]
    saved_levels = {lg: lg.level for lg in loggers if lg.level != logging.NOTSET or lg is root}
    saved_disabled = {lg: lg.disabled for lg in loggers if lg.disabled}
    saved_disable = manager.disable
    original = logging.Logger.callHandlers
    formatter = logging.Formatter()

    def call_handlers(logger: logging.Logger, record: logging.LogRecord) -> None:
        if not (record.name.startswith("sqlalchemy.engine") and record.levelno < logging.WARNING):
            extras = {k: v for k, v in record.__dict__.items() if k not in _STANDARD_RECORD_KEYS}
            lines.append(formatter.format(record) + (f" extra={extras!r}" if extras else ""))
        original(logger, record)

    logging.disable(logging.NOTSET)
    for lg in saved_disabled:
        lg.disabled = False
    for lg in saved_levels:
        lg.setLevel(logging.DEBUG)
    logging.Logger.callHandlers = call_handlers  # type: ignore[method-assign]
    try:
        yield lines
    finally:
        logging.Logger.callHandlers = original  # type: ignore[method-assign]
        for lg, level in saved_levels.items():
            lg.setLevel(level)
        for lg, flag in saved_disabled.items():
            lg.disabled = flag
        logging.disable(saved_disable)


def dump(value: Any) -> str:
    return json.dumps(value, default=str, ensure_ascii=False)


__all__ = [
    "BOT_ID",
    "CHANNEL",
    "GROUP",
    "PERSONAL",
    "activity",
    "capture_debug_logs",
    "channel_state_rows",
    "conversations_of",
    "dump",
    "event_rows",
    "needles_in",
    "needles_in_text",
    "owner_headers_of",
    "remove_collaborators",
    "send",
    "unique",
]
