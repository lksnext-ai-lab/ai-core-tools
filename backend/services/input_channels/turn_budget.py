"""Worst-case time one turn holds its conversation (step_019 sizes the guard wait and the workflow timeout from it).

``turn_holder_budget(cfg)`` = prepare + agent + store + typing stop + reply sends:

* prepare: ``PREPARE_BUDGET_SECONDS`` (one attempt plus the retries that start inside the retry window);
* agent: ``agent_turn.agent_turn_timeout()`` (2 x the run timeout for the in-place HITL reject, plus a margin);
* store: ``(retries + 1)`` lock waits plus the backoff of ``agent_turn.store_reply``;
* typing stop: ``TYPING_STOP_SECONDS``;
* sends: ``max_reply_messages x reply_max_attempts x (PROVIDER_SEND_BUDGET_SECONDS + reply_max_retry_delay_seconds)``
  plus the exponential delay between attempts (``STEP_RETRY_INTERVAL_SECONDS``, backoff 2).

``PROVIDER_SEND_BUDGET_SECONDS`` is a provider-neutral upper bound of one send (the Teams connector's worst case is
about 95 s, see its ``reply`` module).
"""

from __future__ import annotations

from repositories.input_channel_repository import LOCK_TIMEOUT
from services.input_channels import agent_turn
from services.input_channels.typing_indicator import TYPING_STOP_SECONDS
from utils.input_channels_config import InputChannelsConfig

PREPARE_ATTEMPT_SECONDS = 30.0  # one ``prepare_turn`` (a few bounded lock waits and the conversation bind)
PREPARE_RETRY_WINDOW_SECONDS = 15.0  # no new attempt starts after this (``turn_processor._prepare_with_retries``)
PREPARE_BUDGET_SECONDS = PREPARE_ATTEMPT_SECONDS + PREPARE_RETRY_WINDOW_SECONDS
# One row-lock wait of the repository (``LOCK_TIMEOUT``, e.g. "5s"), derived so the two can never drift apart.
STORE_LOCK_WAIT_SECONDS = float(LOCK_TIMEOUT.rstrip("s"))
PROVIDER_SEND_BUDGET_SECONDS = 100.0
# Retry policy of ``ic_send_reply_part_step``: step_019 MUST configure the send step with exactly these values.
STEP_RETRY_INTERVAL_SECONDS = 2.0  # ``interval_seconds``
STEP_RETRY_BACKOFF_RATE = 2.0  # ``backoff_rate``


def store_budget() -> float:
    retries = agent_turn.STORE_RETRY_BACKOFF_SECONDS
    return (len(retries) + 1) * STORE_LOCK_WAIT_SECONDS + sum(retries)


def sends_budget(cfg: InputChannelsConfig) -> float:
    attempts = cfg.reply_max_attempts
    per_attempt = PROVIDER_SEND_BUDGET_SECONDS + cfg.reply_max_retry_delay_seconds
    between = sum(
        STEP_RETRY_INTERVAL_SECONDS * STEP_RETRY_BACKOFF_RATE**k
        for k in range(attempts - 1)
    )
    return cfg.max_reply_messages * (attempts * per_attempt + between)


def turn_holder_budget(cfg: InputChannelsConfig) -> float:
    """Seconds a turn may hold its conversation in the worst case (see the module docstring)."""
    return (
        PREPARE_BUDGET_SECONDS
        + agent_turn.agent_turn_timeout()
        + store_budget()
        + TYPING_STOP_SECONDS
        + sends_budget(cfg)
    )
