"""Database errors of channel writes -> fixed API errors (no driver text, statement parameters or key names)."""

from __future__ import annotations

from typing import NoReturn

from services.input_channels import api_errors as codes
from services.input_channels.api_errors import InputChannelError
from sqlalchemy.exc import DBAPIError, IntegrityError
from utils.db_errors import (
    is_deadlock,
    is_foreign_key_violation,
    is_lock_timeout,
    is_unique_violation,
)
from utils.logger import get_logger

logger = get_logger(__name__)

_NAME_CONSTRAINT = "uq_input_channel_app_name"


def raise_db_error(exc: DBAPIError) -> NoReturn:
    """Lock timeout or deadlock -> retryable 409; anything else -> a fixed 500 (class name logged only)."""
    if is_lock_timeout(exc) or is_deadlock(exc):
        raise InputChannelError(codes.BUSY) from None
    logger.error("Input channel database error: %s", type(exc).__name__)
    raise InputChannelError(codes.INTERNAL_ERROR) from None


def raise_integrity(exc: IntegrityError) -> NoReturn:
    """Foreign key -> invalid agent; name -> name conflict; any other unique key -> one generic conflict."""
    if is_foreign_key_violation(exc):
        raise InputChannelError(codes.INVALID_AGENT) from None
    if is_unique_violation(exc, _NAME_CONSTRAINT):
        raise InputChannelError(codes.NAME_CONFLICT) from None
    if is_unique_violation(exc):
        raise InputChannelError(
            codes.IDENTITY_CONFLICT
        ) from None  # generic: no oracle on keys or Apps
    raise_db_error(exc)
