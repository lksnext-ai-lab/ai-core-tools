"""Rules for reusing the stored API key of an AI, embedding or sandbox service.

The UI only ever gets a masked key, so testing or saving a service without retyping
it reuses the stored one. That is only safe towards the provider and URL the key was
saved for: otherwise whoever edits the service could have the hidden key sent to a
server of their choice.
"""

from typing import Any, Optional

from utils.error_handlers import ValidationError
from utils.secret_utils import PLACEHOLDER_API_KEY, is_masked_key

KEY_REENTRY_REQUIRED_MSG = "The provider or URL has changed. Enter the API key again."


class StoredKeyTargetChangedError(ValidationError):
    """The stored key was requested for another provider or URL than its own."""

    def __init__(self):
        super().__init__(KEY_REENTRY_REQUIRED_MSG)


def _normalize_url(url: Optional[str]) -> str:
    return (url or "").strip().rstrip("/")


def _provider_name(provider: Any) -> str:
    return getattr(provider, "value", provider) or ""


def is_same_key_target(service, provider: Any, endpoint: Optional[str]) -> bool:
    """Whether `provider` and `endpoint` are the ones `service` is stored with."""
    return (
        _provider_name(service.provider) == _provider_name(provider)
        and _normalize_url(service.endpoint) == _normalize_url(endpoint)
    )


def resolve_test_api_key(
    submitted: Optional[str], service, provider: Any, endpoint: Optional[str]
) -> str:
    """The key a connection test must use.

    A typed key is used as is. Without one, the key of `service` (None when creating) is
    used if the target is unchanged. For another target, a masked key is an error and an
    empty one stays empty, so services that need no key can still be tested.
    """
    submitted = submitted or ""
    if submitted and submitted != PLACEHOLDER_API_KEY and not is_masked_key(submitted):
        return submitted
    if service is None or not service.api_key:
        return submitted
    if is_same_key_target(service, provider, endpoint):
        return service.api_key
    if is_masked_key(submitted):
        raise StoredKeyTargetChangedError()
    return submitted


def apply_submitted_api_key(
    service, submitted: Optional[str], provider: Any, endpoint: Optional[str]
) -> None:
    """Set the key of `service` when saving it; a masked key keeps the stored one.

    Call it before assigning the new provider and endpoint to `service`.
    """
    if not is_masked_key(submitted):
        service.api_key = submitted
    elif service.api_key and not is_same_key_target(service, provider, endpoint):
        raise StoredKeyTargetChangedError()
