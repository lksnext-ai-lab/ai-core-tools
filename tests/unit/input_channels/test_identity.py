"""Synthetic identity of an input channel (AC-19) and its billing rule (AD-10)."""

from types import SimpleNamespace
from typing import ClassVar

import pytest
from services.input_channels import hashing, identity
from services.input_channels.error_codes import (
    ALL_ERROR_CODES,
    BILLING_FALLBACK_OWNER,
    INBOUND_ERROR_CODES,
)

EXPECTED_KEYS = {
    "user_id",
    "app_id",
    "input_channel_id",
    "billing_user_id",
    "caller_type_override",
    "trigger",
}


class _FakeCollaboration:
    members: ClassVar[set[tuple[int, int]]] = set()

    def __init__(self, db):
        pass

    def can_user_access_app(self, user_id, app_id):
        return (user_id, app_id) in self.members


class _FakeApps:
    owner_id: int | None = 99

    def __init__(self, db):
        pass

    def get_by_id(self, app_id):
        return (
            None
            if self.owner_id is None
            else SimpleNamespace(app_id=app_id, owner_id=self.owner_id)
        )


@pytest.fixture
def fakes(monkeypatch):
    _FakeCollaboration.members = set()
    _FakeApps.owner_id = 99
    monkeypatch.setattr(identity, "AppCollaborationRepository", _FakeCollaboration)
    monkeypatch.setattr(identity, "AppRepository", _FakeApps)
    return _FakeCollaboration


def _channel(created_by=7):
    return SimpleNamespace(id=5, app_id=3, created_by=created_by)


def test_context_has_exact_keys_and_no_api_key_or_role(fakes):
    fakes.members = {(7, 3)}
    ctx, warning = identity.channel_user_context(None, _channel())
    assert set(ctx) == EXPECTED_KEYS
    assert "api_key" not in ctx and "role" not in ctx
    assert ctx["user_id"] == "input_channel_5"
    assert ctx["app_id"] == 3 and ctx["input_channel_id"] == 5
    assert (
        ctx["caller_type_override"] == "INPUT_CHANNEL"
        and ctx["trigger"] == "input_channel"
    )
    assert warning is None


def test_user_id_is_path_safe_and_not_numeric(fakes):
    ctx, _ = identity.channel_user_context(None, _channel())
    assert ":" not in ctx["user_id"] and not ctx["user_id"].isdigit()


def test_billing_goes_to_creator_when_member(fakes):
    fakes.members = {(7, 3)}
    ctx, warning = identity.channel_user_context(None, _channel(created_by=7))
    assert ctx["billing_user_id"] == 7 and warning is None


def test_billing_falls_back_to_owner_when_created_by_is_none(fakes):
    ctx, warning = identity.channel_user_context(None, _channel(created_by=None))
    assert ctx["billing_user_id"] == 99 and warning == BILLING_FALLBACK_OWNER


def test_billing_falls_back_to_owner_when_creator_no_longer_collaborator(fakes):
    fakes.members = {(8, 3), (7, 4)}  # other user / other app
    ctx, warning = identity.channel_user_context(None, _channel(created_by=7))
    assert ctx["billing_user_id"] == 99 and warning == BILLING_FALLBACK_OWNER


def test_no_billable_user_refuses_the_turn(fakes):
    _FakeApps.owner_id = None  # App missing or owner_id NULL
    for created_by in (None, 7):
        with pytest.raises(identity.BillingUserUnavailableError) as caught:
            identity.channel_user_context(None, _channel(created_by=created_by))
        assert caught.value.code == "CONFIG_INVALID"


def test_caller_type_uses_the_enum_value():
    from models.enums.agent_execution_caller_type import AgentExecutionCallerType

    assert (
        identity.CALLER_TYPE_INPUT_CHANNEL
        == AgentExecutionCallerType.INPUT_CHANNEL.value
    )


def test_quota_user_never_falls_back_to_the_synthetic_user():
    from services.agent_execution_service import _quota_user_id

    assert (
        _quota_user_id(
            {"input_channel_id": 5, "user_id": "input_channel_5", "billing_user_id": 7}
        )
        == 7
    )
    assert (
        _quota_user_id(
            {
                "input_channel_id": 5,
                "user_id": "input_channel_5",
                "billing_user_id": None,
            }
        )
        is None
    )
    # Unchanged for other callers (scheduled tasks share the fallback when created_by is NULL).
    assert (
        _quota_user_id({"user_id": "scheduled_task_1", "billing_user_id": None})
        == "scheduled_task_1"
    )
    assert _quota_user_id({"user_id": 3}) == 3


def test_hashes_are_canonical_and_distinct():
    a = hashing.conversation_key_hash(1, "x")
    assert len(a) == 64 and a == hashing.conversation_key_hash(1, "x")
    assert a != hashing.conversation_key_hash(2, "x")
    # delimiter-concatenation collisions must not happen
    assert hashing.event_key_hash("a", "b,c") != hashing.event_key_hash("a,b", "c")
    assert hashing.event_key_hash("a", "b") != hashing.conversation_key_hash(1, "b")
    assert hashing.short_hash(a) == a[:12]


def test_error_codes_include_inbound_and_service_codes():
    assert INBOUND_ERROR_CODES <= ALL_ERROR_CODES
    assert {
        "AUTH_REJECTED",
        "ACCESS_DENIED",
        "CONFIG_INVALID",
        "AGENT_ERROR",
        "SERVICE_RETIRED",
        "STEP_LIMIT_REACHED",
        "APPROVAL_REQUIRED",
        "QUOTA_EXCEEDED",
        "BILLING_FALLBACK_OWNER",
    } <= ALL_ERROR_CODES
    assert "TOKEN_EXPIRED" in ALL_ERROR_CODES
