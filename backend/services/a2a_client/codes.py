"""Stable A2A client error codes, HTTP statuses and fixed messages (stdlib only).

Messages are fixed and URL-free: they are safe to return to the HTTP edge and to
the local LLM. Never build a message from an SDK/httpx exception text.
"""

from __future__ import annotations

from enum import StrEnum


class A2AErrorCode(StrEnum):
    # Discovery / card
    A2A_CLIENT_DISABLED = "A2A_CLIENT_DISABLED"
    A2A_BLOCKED_DESTINATION = "A2A_BLOCKED_DESTINATION"
    A2A_INVALID_URL = "A2A_INVALID_URL"
    A2A_INVALID_CARD = "A2A_INVALID_CARD"
    A2A_CARD_TOO_LARGE = "A2A_CARD_TOO_LARGE"
    A2A_NO_COMPATIBLE_BINDING = "A2A_NO_COMPATIBLE_BINDING"
    A2A_UNSUPPORTED_PROTOCOL_VERSION = "A2A_UNSUPPORTED_PROTOCOL_VERSION"
    # Calls
    A2A_UNREACHABLE = "A2A_UNREACHABLE"
    A2A_AUTH_FAILED = "A2A_AUTH_FAILED"
    A2A_PROTOCOL_ERROR = "A2A_PROTOCOL_ERROR"
    A2A_TIMEOUT = "A2A_TIMEOUT"
    A2A_RESPONSE_TOO_LARGE = "A2A_RESPONSE_TOO_LARGE"
    A2A_CONTEXT_REJECTED = "A2A_CONTEXT_REJECTED"
    A2A_HOP_LIMIT = "A2A_HOP_LIMIT"
    # Files
    A2A_FILE_NOT_FOUND = "A2A_FILE_NOT_FOUND"
    A2A_FILE_REJECTED = "A2A_FILE_REJECTED"
    A2A_FILES_TOO_LARGE = "A2A_FILES_TOO_LARGE"
    A2A_FILE_TYPE_NOT_ACCEPTED = "A2A_FILE_TYPE_NOT_ACCEPTED"
    # Connections
    A2A_NAME_CONFLICT = "A2A_NAME_CONFLICT"
    A2A_CONNECTION_NOT_FOUND = "A2A_CONNECTION_NOT_FOUND"
    A2A_RPC_ORIGIN_NOT_CONFIRMED = "A2A_RPC_ORIGIN_NOT_CONFIRMED"
    A2A_CONNECTION_CHANGED = "A2A_CONNECTION_CHANGED"
    A2A_NOT_VERIFIED = "A2A_NOT_VERIFIED"
    A2A_CREDENTIALS_REQUIRED = "A2A_CREDENTIALS_REQUIRED"
    A2A_REMOTE_FAILED = "A2A_REMOTE_FAILED"


_C = A2AErrorCode

# HTTP status per code (AD-14). Codes that never reach the HTTP edge still get a sensible status.
HTTP_STATUS: dict[A2AErrorCode, int] = {
    _C.A2A_CONNECTION_NOT_FOUND: 400,
    _C.A2A_NAME_CONFLICT: 409,
    _C.A2A_RPC_ORIGIN_NOT_CONFIRMED: 422,
    _C.A2A_CONNECTION_CHANGED: 409,
    _C.A2A_NOT_VERIFIED: 422,
    _C.A2A_CREDENTIALS_REQUIRED: 422,
    _C.A2A_BLOCKED_DESTINATION: 400,
    _C.A2A_INVALID_URL: 400,
    _C.A2A_INVALID_CARD: 422,
    _C.A2A_CARD_TOO_LARGE: 422,
    _C.A2A_NO_COMPATIBLE_BINDING: 422,
    _C.A2A_UNSUPPORTED_PROTOCOL_VERSION: 422,
    _C.A2A_FILE_NOT_FOUND: 422,
    _C.A2A_FILE_REJECTED: 422,
    _C.A2A_FILES_TOO_LARGE: 422,
    _C.A2A_FILE_TYPE_NOT_ACCEPTED: 422,
    _C.A2A_HOP_LIMIT: 422,
    _C.A2A_UNREACHABLE: 502,
    _C.A2A_AUTH_FAILED: 502,
    _C.A2A_PROTOCOL_ERROR: 502,
    _C.A2A_TIMEOUT: 502,
    _C.A2A_RESPONSE_TOO_LARGE: 502,
    _C.A2A_CONTEXT_REJECTED: 502,
    _C.A2A_REMOTE_FAILED: 502,
    _C.A2A_CLIENT_DISABLED: 503,
}

# Fixed, URL-free, secret-free messages (also used as the tool-result text).
MESSAGES: dict[A2AErrorCode, str] = {
    _C.A2A_CLIENT_DISABLED: "The remote agent (A2A) client is disabled on this server.",
    _C.A2A_BLOCKED_DESTINATION: "The destination is not allowed.",
    _C.A2A_INVALID_URL: "The URL is not valid.",
    _C.A2A_INVALID_CARD: "The remote agent card is not valid.",
    _C.A2A_CARD_TOO_LARGE: "The remote agent card is too large.",
    _C.A2A_NO_COMPATIBLE_BINDING: "The remote agent offers no supported protocol binding.",
    _C.A2A_UNSUPPORTED_PROTOCOL_VERSION: "The remote agent protocol version is not supported.",
    _C.A2A_UNREACHABLE: "The remote agent could not be reached.",
    _C.A2A_AUTH_FAILED: "The remote agent rejected the credentials.",
    _C.A2A_PROTOCOL_ERROR: "The remote agent returned an unexpected response.",
    _C.A2A_TIMEOUT: "The remote agent did not answer in time.",
    _C.A2A_RESPONSE_TOO_LARGE: "The remote agent response is too large.",
    _C.A2A_CONTEXT_REJECTED: "The remote agent no longer knows this conversation.",
    _C.A2A_HOP_LIMIT: "The maximum agent delegation depth was reached.",
    _C.A2A_FILE_NOT_FOUND: "A file to send was not found.",
    _C.A2A_FILE_REJECTED: "A file to send was rejected.",
    _C.A2A_FILES_TOO_LARGE: "The files to send are too large.",
    _C.A2A_FILE_TYPE_NOT_ACCEPTED: "The remote agent does not accept this file type.",
    _C.A2A_NAME_CONFLICT: "A remote agent connection with this name already exists.",
    _C.A2A_CONNECTION_NOT_FOUND: "Remote agent connection not found.",
    _C.A2A_CONNECTION_CHANGED: "The connection was changed by someone else. Reload it and try again.",
    _C.A2A_RPC_ORIGIN_NOT_CONFIRMED: (
        "The remote agent serves calls from a different origin than its card. Confirm that origin to continue."
    ),
    _C.A2A_NOT_VERIFIED: (
        "The connection has not been verified against the live agent card yet. Refresh it first."
    ),
    _C.A2A_REMOTE_FAILED: "The remote agent reported a failure.",
    _C.A2A_CREDENTIALS_REQUIRED: "The connection target changed: re-enter the credentials before saving.",
}


class SkipReason(StrEnum):
    """Why a file received from a remote agent was not saved."""

    TOO_LARGE = "too_large"
    TOO_MANY = "too_many"
    TOTAL_LIMIT = "total_limit"
    TIME_BUDGET = "time_budget"
    BLOCKED_DESTINATION = "blocked_destination"
    UNSUPPORTED_SCHEME = "unsupported_scheme"
    UNSUPPORTED_TYPE = "unsupported_type"
    DOWNLOAD_FAILED = "download_failed"
    NO_WORKSPACE = "no_workspace"
    WRITE_FAILED = "write_failed"
