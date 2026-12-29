"""Errors of the input channels admin API (AD-13): stable codes, fixed messages, mapped HTTP statuses.

These are the codes of HTTP responses. The codes persisted on channels and events by the runtime
(``last_error_code``, event ``error_code``) live in ``error_codes.py``; the two sets are unrelated.

The messages are constants: no provider detail, identifier, secret or message text ever reaches a client
through them, and the two conflict codes are generic so they cannot be used as an existence oracle.
"""

from __future__ import annotations

from utils.error_handlers import AppError

DISABLED = "INPUT_CHANNELS_DISABLED"
NOT_FOUND = "INPUT_CHANNEL_NOT_FOUND"
INVALID_CONFIG = "INPUT_CHANNEL_INVALID_CONFIG"
INVALID_AGENT = "INPUT_CHANNEL_INVALID_AGENT"
CREDENTIALS_REQUIRED = "INPUT_CHANNEL_CREDENTIALS_REQUIRED"
UNKNOWN_PROVIDER = "INPUT_CHANNEL_UNKNOWN_PROVIDER"
NAME_CONFLICT = "INPUT_CHANNEL_NAME_CONFLICT"
IDENTITY_CONFLICT = "INPUT_CHANNEL_IDENTITY_CONFLICT"
RATE_LIMITED = "INPUT_CHANNEL_RATE_LIMITED"
CONNECTION_TEST_FAILED = "INPUT_CHANNEL_CONNECTION_TEST_FAILED"
LIMIT_REACHED = "INPUT_CHANNEL_LIMIT_REACHED"
BUSY = "INPUT_CHANNEL_BUSY"
INTERNAL_ERROR = "INPUT_CHANNEL_INTERNAL_ERROR"
CHANGED = "INPUT_CHANNEL_CHANGED"

_CATALOGUE: dict[str, tuple[int, str]] = {
    DISABLED: (503, "Input channels are disabled on this server."),
    NOT_FOUND: (404, "Input channel not found."),
    INVALID_CONFIG: (400, "The channel configuration is invalid."),
    INVALID_AGENT: (400, "The selected agent cannot be used by an input channel."),
    CREDENTIALS_REQUIRED: (400, "Credentials are required for this change."),
    UNKNOWN_PROVIDER: (400, "Unknown or unsupported input channel provider."),
    NAME_CONFLICT: (409, "A channel with this name already exists in this App."),
    IDENTITY_CONFLICT: (409, "The channel could not be saved because of a conflict."),
    CONNECTION_TEST_FAILED: (
        400,
        "The connection test failed; the channel was not saved.",
    ),
    LIMIT_REACHED: (409, "This App has reached the maximum number of input channels."),
    BUSY: (409, "The channel is busy. Try again shortly."),
    INTERNAL_ERROR: (500, "The channel could not be saved. Try again later."),
    CHANGED: (
        409,
        "The channel was modified at the same time. Reload it and try again.",
    ),
}


class InputChannelError(AppError):
    """An input channels failure at the HTTP edge (``code`` is one of the constants above)."""

    def __init__(self, code: str) -> None:
        status, message = _CATALOGUE[code]
        self.code = code
        super().__init__(message, code, status)
