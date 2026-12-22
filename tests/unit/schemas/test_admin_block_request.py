"""The block reason is required when blocking an app, and ignored when unblocking."""
import pytest
from pydantic import ValidationError
from schemas.admin_schemas import BLOCK_REASON_MAX_LENGTH, AdminAppBlockRequest


@pytest.mark.parametrize("reason", [None, "", "   "])
def test_blocking_without_a_reason_is_rejected(reason):
    with pytest.raises(ValidationError, match="block_reason is required"):
        AdminAppBlockRequest(is_admin_blocked=True, block_reason=reason)


def test_reason_is_trimmed():
    assert AdminAppBlockRequest(is_admin_blocked=True, block_reason="  Abuse  ").block_reason == "Abuse"


def test_unblocking_needs_no_reason():
    assert AdminAppBlockRequest(is_admin_blocked=False).block_reason is None


def test_reason_length_is_capped():
    with pytest.raises(ValidationError):
        AdminAppBlockRequest(is_admin_blocked=True, block_reason="x" * (BLOCK_REASON_MAX_LENGTH + 1))
