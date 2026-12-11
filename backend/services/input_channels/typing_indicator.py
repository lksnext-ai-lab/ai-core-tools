"""Best-effort "typing" indicator while the agent runs (FR-8.1), for providers that support it.

Provider-neutral: it only uses the generic inbound contract. The indicator is renewed every
``typing_refresh_seconds`` (at most :data:`MAX_TYPING_RENEWALS` times) in a task of its own that is cancelled when
the agent finishes. It stops by itself when the kill switch is off, when the provider answers anything but
accepted/retryable (credentials rejected, conversation gone), and when the channel is disabled or deleted (checked
every :data:`ACTIVE_CHECK_EVERY` renewals). It never fails the turn and never logs more than the class name.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping

from connectors.core.inbound_types import ReplyResult, ReplyStatus
from services.input_channels.turn_context import (
    ChannelRuntime,
    channel_is_active,
    kill_switch_active,
)
from starlette.concurrency import run_in_threadpool
from utils.logger import get_logger

logger = get_logger(__name__)

MAX_TYPING_RENEWALS = 40
ACTIVE_CHECK_EVERY = 4
TYPING_STOP_SECONDS = (
    5.0  # how long ``stop_typing`` waits for the task (``turn_budget`` counts it)
)
_CONTINUE = (ReplyStatus.ACCEPTED, ReplyStatus.RETRYABLE)


async def _loop(runtime: ChannelRuntime, reply_ref: Mapping[str, str]) -> None:
    try:
        ref = runtime.provider.restore_reply_reference(runtime.scope, reply_ref)
        refresh = runtime.caps.typing_refresh_seconds
        for index in range(MAX_TYPING_RENEWALS + 1):
            if not kill_switch_active():
                return
            if (
                index
                and index % ACTIVE_CHECK_EVERY == 0
                and not await run_in_threadpool(channel_is_active, runtime.channel_id)
            ):
                return
            result = await runtime.provider.send_typing(
                runtime.settings, runtime.scope, ref
            )
            if isinstance(result, ReplyResult) and result.status not in _CONTINUE:
                return
            if not refresh:
                return
            await asyncio.sleep(refresh)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - cosmetic feature: never affects the turn
        logger.warning("Input channel typing indicator stopped: %s", type(exc).__name__)


def start_typing(
    runtime: ChannelRuntime, reply_ref: Mapping[str, str]
) -> asyncio.Task[None] | None:
    """Start the indicator task, or ``None`` when the provider has no typing indicator."""
    if not runtime.caps.typing_indicator:
        return None
    return asyncio.create_task(_loop(runtime, reply_ref))


async def stop_typing(task: asyncio.Task[None] | None) -> None:
    """Cancel the indicator task and wait for it. Cancellation of the CALLER always propagates.

    ``asyncio.wait`` raises ``CancelledError`` when the caller is cancelled while waiting (and ``asyncio.timeout``
    around this call turns it into ``TimeoutError``); ``cancelling()`` also catches a caller cancellation that
    arrived just as the task finished.
    """
    if task is None:
        return
    task.cancel()
    _, pending = await asyncio.wait({task}, timeout=TYPING_STOP_SECONDS)
    if pending:
        # Cosmetic task that ignores its cancellation: abandon it rather than hold the conversation.
        logger.warning(
            "Input channel typing task did not stop in time: %s", type(task).__name__
        )
    elif not task.cancelled() and task.exception() is not None:
        logger.debug("Input channel typing task ended with an error")
    current = asyncio.current_task()
    if current is not None and current.cancelling() > 0:
        raise asyncio.CancelledError
