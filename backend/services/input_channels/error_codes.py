"""Stable error codes of the input channels persisted by the runtime (database, translated by the frontend).

The codes of the admin API HTTP responses are in ``api_errors.py``.
"""

from __future__ import annotations

from connectors.core.inbound_types import InboundErrorCode

AUTH_REJECTED = InboundErrorCode.AUTH_REJECTED.value
ACCESS_DENIED = InboundErrorCode.ACCESS_DENIED.value
PROVIDER_UNAVAILABLE = InboundErrorCode.PROVIDER_UNAVAILABLE.value
PROVIDER_THROTTLED = InboundErrorCode.PROVIDER_THROTTLED.value
TIMEOUT_AFTER_SEND = InboundErrorCode.TIMEOUT_AFTER_SEND.value
CONFIG_INVALID = "CONFIG_INVALID"
AGENT_ERROR = "AGENT_ERROR"
SERVICE_RETIRED = "SERVICE_RETIRED"
STEP_LIMIT_REACHED = "STEP_LIMIT_REACHED"
APPROVAL_REQUIRED = "APPROVAL_REQUIRED"
QUOTA_EXCEEDED = "QUOTA_EXCEEDED"
BILLING_FALLBACK_OWNER = "BILLING_FALLBACK_OWNER"
# Event failure code of a turn blocked by a stale approval (not the App Chat 409 CONVERSATION_BUSY meaning).
CONVERSATION_BUSY = "CONVERSATION_BUSY"
# The conversation lock was not obtained in time (a previous turn held it for the whole worst-case budget).
CONVERSATION_BUSY_TIMEOUT = "CONVERSATION_BUSY_TIMEOUT"
# Set by the maintenance sweep (never by a turn): the event's DBOS workflow ended (or was cancelled as overdue)
# without finishing the event / the event stayed open longer than ``INPUT_CHANNELS_STUCK_EVENT_HOURS``.
WORKFLOW_LOST = "WORKFLOW_LOST"
STUCK_EVENT = "STUCK_EVENT"

SERVICE_ERROR_CODES = frozenset(
    {
        AUTH_REJECTED,
        ACCESS_DENIED,
        CONFIG_INVALID,
        AGENT_ERROR,
        SERVICE_RETIRED,
        STEP_LIMIT_REACHED,
        APPROVAL_REQUIRED,
        QUOTA_EXCEEDED,
        BILLING_FALLBACK_OWNER,
        CONVERSATION_BUSY,
        CONVERSATION_BUSY_TIMEOUT,
        WORKFLOW_LOST,
        STUCK_EVENT,
    }
)
INBOUND_ERROR_CODES = frozenset(code.value for code in InboundErrorCode)
ALL_ERROR_CODES = SERVICE_ERROR_CODES | INBOUND_ERROR_CODES
