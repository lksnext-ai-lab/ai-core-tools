"""Webhook ingestion (AD-11 steps 3-9). Provider neutral: no provider key, no ``dbos``, no ``scheduling``.

Order, all fail closed: resolve the channel (uniform 404) -> provider body cap (413) -> ``verify`` (generic 401;
503 when the provider says its keys are temporarily unavailable or the deadline expires) -> ``parse`` (400) ->
ignorable / not addressed to the bot (200) -> ``check_access`` (403) -> processing available (503, nothing
registered) -> ONE registration transaction (``event_registry.register``: duplicate check FIRST, then the rate
budgets, so a platform retry never spends budget) -> COMMIT -> enqueue through the workflow port -> best-effort
markers. The registration is committed BEFORE the enqueue; an enqueue failure leaves the row ``queued`` without
``enqueued_at`` (503; a duplicate re-enqueues idempotently).

Time budget: the platform's delivery window is ~15 s, so the whole request is held to ``REQUEST_DEADLINE_S``. The
stages are bounded individually (``verify`` by ``VERIFY_DEADLINE_S``; registration row locks by the smaller of 5 s
and what remains; the enqueue by the ``EventEnqueuer`` contract) and every later stage is checked against what is
left: with too little time the request answers 503 (registered work is repaired by the platform's retry, which is a
duplicate that re-enqueues idempotently). Best-effort writes use a 200 ms lock timeout each.

Per-sender state (rate counters, threads, events) is written only after ``check_access``. All sync database and CPU
work runs in the threadpool; the channel lock is never held while awaiting anything. Nothing here logs or stores
request bodies, headers, text, names or ids of the sender.
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime
from functools import partial
from http import HTTPStatus

from connectors.core.inbound import InboundMessage, RawInboundRequest, VerifiedRequest
from connectors.core.inbound_types import (
    ConversationKind,
    InboundAuthError,
    InboundEventKind,
    InboundUnavailableError,
)
from services.input_channels import error_codes, rate_limits, workflow_port
from services.input_channels import event_registry as registry
from services.input_channels.attribution import AgentInput, build_agent_input
from services.input_channels.event_registry import (
    Duplicate,
    Registered,
    RegisterFlags,
    RegistrableMessage,
    Silent,
)
from services.input_channels.hashing import short_hash
from services.input_channels.ingest_effects import enqueue, note_error
from services.input_channels.ingest_target import canonical_public_id, resolve_target
from services.input_channels.ingest_types import (
    ChannelTarget,
    IngestResult,
    MalformedRequestError,
    Rejection,
    build_raw_request,
)
from services.input_channels.observability import log_event
from services.input_channels.runtime_errors import RuntimeBusyError
from services.input_channels.system_messages import SystemMessageKey
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from utils.input_channels_config import InputChannelsConfig
from utils.logger import get_logger

logger = get_logger(__name__)

# Deadline of ``verify``: above 2 x the 5 s key-fetch timeout of ``AsyncJwksCache`` (its own refresh deadline), so
# a first-time key download can complete, and below Bot Framework's ~15 s delivery window.
VERIFY_DEADLINE_S = 12.0
# One "too many messages" notice per conversation per window (decided in ``register`` under the thread lock).
RATE_NOTICE_WINDOW_S = 60
# Whole-request budget (the platform's window is ~15 s) and the minimum time worth starting a stage with.
REQUEST_DEADLINE_S = 13.0
MIN_STAGE_S = 1.0
MAX_REGISTER_LOCK_S = 5.0

__all__ = [
    "IngestResult",
    "MalformedRequestError",
    "build_raw_request",
    "canonical_public_id",
    "handle_inbound",
]


class _Flow:
    """Mutable log context of one request; ``finish`` logs exactly one ``input_channel.event`` line."""

    def __init__(self, target: ChannelTarget, started: float) -> None:
        self.target = target
        self.started = started
        self.event_hash: str | None = None

    def remaining(self) -> float:
        """Seconds left of the request deadline."""
        return REQUEST_DEADLINE_S - (time.monotonic() - self.started)

    def finish(
        self,
        status: HTTPStatus,
        outcome: str,
        error_code: str | None = None,
        retry_after: int | None = None,
    ) -> IngestResult:
        log_event(
            outcome,
            channel_id=self.target.channel_id,
            provider_key=self.target.provider_key,
            event_hash=self.event_hash,
            duration_ms=(time.monotonic() - self.started) * 1000.0,
            error_code=error_code,
        )
        return IngestResult(status, outcome, retry_after)


# ------------------------------------------------------------------ registration


def _charge(
    charges: list[rate_limits.MessageCharge],
    channel_id: int,
    sender_id: str,
    cfg: InputChannelsConfig,
) -> bool:
    """The ``consume_rate_budget`` callable of ``register``: spends the budgets, remembers what for a refund."""
    charge = rate_limits.charge_message(
        channel_id,
        sender_id,
        channel_limit_per_minute=cfg.channel_rate_limit_per_minute,
        sender_limit_per_minute=cfg.sender_rate_limit_per_minute,
    )
    charges.append(charge)
    return charge.limited


def _registrable(message: InboundMessage) -> RegistrableMessage | None:
    """The fields ``register`` reads, or ``None`` when the message lacks what a reply needs."""
    if (
        message.reply_ref is None
        or message.conversation_kind is None
        or not message.event_id
        or not message.external_conversation_id
    ):
        return None
    return RegistrableMessage(
        event_id=message.event_id,
        external_conversation_id=message.external_conversation_id,
        conversation_kind=message.conversation_kind,
        reply_data=message.reply_ref.to_storage(),
    )


def _plan_input(
    message: InboundMessage, target: ChannelTarget, cfg: InputChannelsConfig
) -> tuple[AgentInput | None, RegisterFlags]:
    """Agent input and flags: empty / attachments-only messages become notices that never run the agent."""
    text = message.text or ""
    attachments = message.attachment_count
    if not text.strip():
        key = (
            SystemMessageKey.ATTACHMENTS_ONLY
            if attachments
            else SystemMessageKey.EMPTY_MESSAGE
        )
        return None, RegisterFlags(notice_key=key)
    agent_input = build_agent_input(
        text,
        message.conversation_kind or ConversationKind.PERSONAL,
        message.sender_display_name,
        message.sender_id or "",
        target.channel_id,
        cfg.max_input_chars,
    )
    return agent_input, RegisterFlags(attachments_ignored=attachments > 0)


def _register_sync(
    db: Session,
    target: ChannelTarget,
    message: InboundMessage,
    registrable: RegistrableMessage,
    cfg: InputChannelsConfig,
    now: datetime,
    lock_timeout: str,
) -> registry.RegisterOutcome:
    """Input planning + registration (one transaction, committed).

    If anything escapes after the budgets were charged, they are given back: the platform will retry the message
    and it must not count twice.
    """
    charges: list[rate_limits.MessageCharge] = []
    agent_input, flags = _plan_input(message, target, cfg)
    try:
        return registry.register(
            db,
            channel_id=target.channel_id,
            message=registrable,
            agent_input=agent_input,
            flags=flags,
            consume_rate_budget=partial(
                _charge, charges, target.channel_id, message.sender_id or "", cfg
            ),
            notice_window_s=RATE_NOTICE_WINDOW_S,
            lock_timeout=lock_timeout,
            max_waiting=cfg.max_queued_per_conversation,
            now=now,
        )
    except BaseException:
        for charge in charges:
            rate_limits.refund_message(charge)
        raise


# ------------------------------------------------------------------ verification


class _VerifyRejected(Exception):
    def __init__(self, code: str) -> None:
        super().__init__("verification rejected")
        self.code = code


class _VerifyUnavailable(Exception):
    def __init__(self) -> None:
        super().__init__("verification unavailable")


async def _verify(
    target: ChannelTarget, raw: RawInboundRequest, deadline_s: float = VERIFY_DEADLINE_S
) -> VerifiedRequest:
    """The verified request, or ``_VerifyRejected`` (generic 401) / ``_VerifyUnavailable`` (retryable 503).

    The provider's "keys temporarily unavailable" signal and the deadline are unavailability; every other failure
    is a rejection (fail closed).
    """
    try:
        async with asyncio.timeout(deadline_s):
            return await target.provider.verify(raw, target.settings, target.scope)
    except InboundAuthError as exc:
        code = exc.code.value
    except (InboundUnavailableError, TimeoutError):
        code = None  # any TimeoutError counts as unavailability: nothing says the request itself is bad
    except Exception as exc:  # noqa: BLE001 - fail closed, class name only
        logger.warning("Input channel verification failed: %s", type(exc).__name__)
        code = error_codes.AUTH_REJECTED
    if code is None:
        raise _VerifyUnavailable
    raise _VerifyRejected(code)


# ------------------------------------------------------------------ the flow


async def handle_inbound(
    db: Session,
    *,
    public_id: str,
    raw: RawInboundRequest,
    cfg: InputChannelsConfig,
    now: datetime,
    client_ip: str,
    started: float | None = None,
) -> IngestResult:
    """Process one webhook request (AD-11 steps 3-9) and say what to answer.

    Args:
        db: Request session (used only through the threadpool; every transaction ends before the next await).
        public_id: The address segment of the webhook URL (untrusted).
        raw: The request as received (body already capped by the router).
        cfg: Input channels configuration.
        now: Receive time.
        client_ip: Source IP bucket of the request (for the pre-authentication budgets).
        started: ``time.monotonic()`` taken when the request ARRIVED (the router takes it before the body read), so
            the request deadline covers the whole request; defaults to now.

    Returns:
        ``IngestResult`` with the HTTP status (bodies are uniform and fixed in the router) and the log outcome.
    """
    started = time.monotonic() if started is None else started
    target = await run_in_threadpool(resolve_target, db, public_id)
    ip_limit = cfg.ip_rate_limit_per_minute
    if isinstance(target, Rejection):
        # Unresolved (uniform 404): one per-IP key, whatever id was sent (see ``rate_limits``).
        retry = rate_limits.charge_unresolved(client_ip, ip_limit)
        if retry is not None:
            return IngestResult(HTTPStatus.TOO_MANY_REQUESTS, "rate_limited", retry)
        if target.channel_id is not None and target.error_code:
            await note_error(db, target.channel_id, target.error_code, now)
            log_event(
                target.result.outcome,
                channel_id=target.channel_id,
                provider_key=target.provider_key,
                error_code=target.error_code,
            )
        return target.result
    flow = _Flow(target, started)
    retry = rate_limits.charge_resolved(client_ip, public_id, ip_limit)
    if retry is not None:
        return flow.finish(HTTPStatus.TOO_MANY_REQUESTS, "rate_limited", retry_after=retry)
    if len(raw.body) > target.caps.max_body_bytes:
        return flow.finish(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "rejected_body")

    # Normal case: ``VERIFY_DEADLINE_S`` (> 2 x the key-fetch timeout, per the provider contract). It is clamped
    # to what the request deadline still allows (slow body read, slow lookup); with no room left verify is skipped.
    verify_budget = min(VERIFY_DEADLINE_S, flow.remaining() - MIN_STAGE_S)
    if verify_budget <= 0:
        return flow.finish(HTTPStatus.SERVICE_UNAVAILABLE, "unavailable")
    try:
        verified = await _verify(target, raw, verify_budget)
    except _VerifyUnavailable:
        # Not an authentication verdict: nothing is registered. The channel shows it (rate limited) so a
        # misconfigured tenant does not fail silently forever.
        await note_error(db, target.channel_id, error_codes.PROVIDER_UNAVAILABLE, now)
        return flow.finish(
            HTTPStatus.SERVICE_UNAVAILABLE, "unavailable", error_codes.PROVIDER_UNAVAILABLE
        )
    except _VerifyRejected as rejected:
        await note_error(db, target.channel_id, rejected.code, now)
        return flow.finish(HTTPStatus.UNAUTHORIZED, "rejected_auth", rejected.code)

    try:
        message = await run_in_threadpool(
            partial(target.provider.parse, verified, scope=target.scope)
        )
    except ValueError:
        return flow.finish(HTTPStatus.BAD_REQUEST, "rejected_payload")
    if message.kind is not InboundEventKind.MESSAGE:
        return flow.finish(HTTPStatus.OK, "ignored")
    shared = message.conversation_kind in (
        ConversationKind.GROUP,
        ConversationKind.CHANNEL,
    )
    if target.caps.mention_required_in_shared and shared and not message.addressed_to_bot:
        return flow.finish(HTTPStatus.OK, "ignored")
    registrable = _registrable(message)
    if registrable is None:
        return flow.finish(HTTPStatus.BAD_REQUEST, "rejected_payload")

    # Nothing per sender is written before this point (rate counters, threads, events).
    if not target.provider.check_access(target.settings, message).allowed:
        await note_error(db, target.channel_id, error_codes.ACCESS_DENIED, now)
        return flow.finish(HTTPStatus.FORBIDDEN, "rejected_access", error_codes.ACCESS_DENIED)

    if not workflow_port.is_available():
        return flow.finish(HTTPStatus.SERVICE_UNAVAILABLE, "unavailable")

    remaining = flow.remaining()
    if remaining < MIN_STAGE_S:
        return flow.finish(HTTPStatus.SERVICE_UNAVAILABLE, "unavailable")
    lock_timeout = f"{int(min(MAX_REGISTER_LOCK_S, remaining - 0.5) * 1000)}ms"
    try:
        outcome = await run_in_threadpool(
            _register_sync, db, target, message, registrable, cfg, now, lock_timeout
        )
    except RuntimeBusyError:
        return flow.finish(HTTPStatus.SERVICE_UNAVAILABLE, "busy")
    except Exception as exc:  # noqa: BLE001 - deliberately a retryable 503 for ANY failure (e.g. a value the
        # database refuses): the platform retries, nothing leaks, and only the class name is logged.
        logger.warning("Input channel registration failed: %s", type(exc).__name__)
        return flow.finish(HTTPStatus.SERVICE_UNAVAILABLE, "error")
    return await _after_registration(db, flow, outcome, now)


async def _after_registration(
    db: Session,
    flow: _Flow,
    outcome: registry.RegisterOutcome,
    now: datetime,
) -> IngestResult:
    limited = outcome.rate_limited
    if isinstance(outcome, Silent):
        return flow.finish(HTTPStatus.OK, "rate_limited" if limited else "cancelled")
    flow.event_hash = short_hash(outcome.event_key_hash)
    if isinstance(outcome, Duplicate) and outcome.terminal:
        return flow.finish(HTTPStatus.OK, "duplicate")
    if flow.remaining() < MIN_STAGE_S:
        # Too late to enqueue inside the platform's window: the row stays ``queued`` without ``enqueued_at`` and
        # the retry (a duplicate) or maintenance enqueues it idempotently.
        return flow.finish(HTTPStatus.SERVICE_UNAVAILABLE, "enqueue_failed")
    queued = await enqueue(
        db,
        event_id=outcome.event_id,
        channel_id=flow.target.channel_id,
        event_key_hash=outcome.event_key_hash,
        partition_key=outcome.partition_key,
        notice=outcome.notice,
        touch_last_event=isinstance(outcome, Registered),
        now=now,
        deadline_s=flow.remaining(),
    )
    if not queued:
        return flow.finish(HTTPStatus.SERVICE_UNAVAILABLE, "enqueue_failed")
    if isinstance(outcome, Duplicate):
        return flow.finish(HTTPStatus.OK, "duplicate")
    return flow.finish(HTTPStatus.OK, "rate_limited" if limited else "accepted")
