"""Synthetic identity a channel runs its agent with (AD-10).

The context has no ``api_key`` and no role: the channel is not a user. Its conversations belong to the
channel (``user_id`` NULL) and usage is billed to a real member of the App.
"""

from __future__ import annotations

from typing import Any

from models.enums.agent_execution_caller_type import AgentExecutionCallerType
from models.input_channel import InputChannel
from repositories.app_collaboration_repository import AppCollaborationRepository
from repositories.app_repository import AppRepository
from services.input_channels import error_codes
from sqlalchemy.orm import Session

CALLER_TYPE_INPUT_CHANNEL = AgentExecutionCallerType.INPUT_CHANNEL.value
TRIGGER_INPUT_CHANNEL = "input_channel"


class BillingUserUnavailableError(Exception):
    """No user can be billed for the channel (App missing, or no owner and the creator is not a member).

    The turn must be refused with ``code`` (``CONFIG_INVALID``).
    """

    code = error_codes.CONFIG_INVALID

    def __init__(self) -> None:
        super().__init__("no billable user for the input channel")


def channel_storage_user_id(channel_id: int) -> str:
    """The synthetic ``user_id`` of a channel (storage paths, conversation owner); no colon, like tasks."""
    return f"input_channel_{channel_id}"


def _resolve_billing_user(
    db: Session, channel: InputChannel
) -> tuple[int | None, str | None]:
    """The creator if still owner/ACCEPTED collaborator of the App, else the App owner plus a warning."""
    created_by = channel.created_by
    if created_by is not None and AppCollaborationRepository(db).can_user_access_app(
        created_by, channel.app_id
    ):
        return created_by, None
    app = AppRepository(db).get_by_id(channel.app_id)
    owner_id = app.owner_id if app is not None else None
    if owner_id is None:
        raise BillingUserUnavailableError
    return owner_id, error_codes.BILLING_FALLBACK_OWNER


def channel_user_context(
    db: Session, channel: InputChannel
) -> tuple[dict[str, Any], str | None]:
    """Build the execution user context of ``channel`` and the billing ``warning_code`` (or None).

    Args:
        db: Database session.
        channel: The input channel the turn belongs to.

    Returns:
        ``(context, warning_code)``; the caller persists ``warning_code`` in ``input_channel.warning_code``.
        ``billing_user_id`` is never None.

    Raises:
        BillingUserUnavailableError: nobody can be billed; the turn must be refused (``CONFIG_INVALID``).
    """
    billing_user_id, warning_code = _resolve_billing_user(db, channel)
    context = {
        "user_id": channel_storage_user_id(channel.id),
        "app_id": channel.app_id,
        "input_channel_id": channel.id,
        "billing_user_id": billing_user_id,
        "caller_type_override": CALLER_TYPE_INPUT_CHANNEL,
        "trigger": TRIGGER_INPUT_CHANNEL,
    }
    return context, warning_code
