"""Pure parts of the webhook ingestion: raw request building, registration view, input planning (step_017)."""

from types import SimpleNamespace

import pytest
from connectors.core.inbound import InboundMessage
from connectors.core.inbound_types import (
    ConversationKind,
    InboundEventKind,
    InboundScope,
)
from connectors.registry import find_input_provider
from services.input_channels import ingest
from services.input_channels.ingest_types import (
    MalformedRequestError,
    build_raw_request,
)
from services.input_channels.system_messages import SystemMessageKey

REPLY_DATA = {"service_url": "https://smba.trafficmanager.net/emea/", "conversation_id": "c", "activity_id": "a"}


def raw(headers):
    return build_raw_request(method="POST", path="/p", headers=headers, query={}, body=b"{}")


def test_repeated_headers_are_merged_but_a_repeated_authorization_is_rejected():
    request = raw([("X-Forwarded-For", "1.1.1.1"), ("x-forwarded-for", "2.2.2.2"), ("Authorization", "Bearer a")])
    assert request.headers["x-forwarded-for"] == "1.1.1.1, 2.2.2.2"
    with pytest.raises(MalformedRequestError):
        raw([("Authorization", "Bearer a"), ("authorization", "Bearer b")])


def test_malformed_request_error_has_a_fixed_message():
    with pytest.raises(MalformedRequestError) as exc:
        build_raw_request(method="POST", path="/p", headers=[("a", 1)], query={}, body=b"")  # type: ignore[list-item]
    assert str(exc.value) == "malformed inbound request"


def message(text="hello", attachments=0, kind=ConversationKind.PERSONAL, with_ref=True):
    scope = InboundScope(app_id=1, channel_id=2)
    ref = None
    if with_ref:
        ref = find_input_provider("teams_bot").restore_reply_reference(scope, REPLY_DATA)
    return InboundMessage(
        provider_key="p", kind=InboundEventKind.MESSAGE, ignore_reason=None, event_id="e",
        external_conversation_id="conv", conversation_kind=kind, addressed_to_bot=True, sender_id="s",
        sender_display_name="Ann", external_tenant_id="t", text=text, attachment_count=attachments, reply_ref=ref,
    )


CFG = SimpleNamespace(max_input_chars=100)
TARGET = SimpleNamespace(channel_id=2)


@pytest.mark.parametrize(
    ("text", "attachments", "key"),
    [
        ("", 0, SystemMessageKey.EMPTY_MESSAGE),
        ("   \n", 0, SystemMessageKey.EMPTY_MESSAGE),
        ("", 2, SystemMessageKey.ATTACHMENTS_ONLY),
    ],
)
def test_messages_without_text_become_notices_that_do_not_run_the_agent(text, attachments, key):
    agent_input, flags = ingest._plan_input(message(text, attachments), TARGET, CFG)
    assert agent_input is None and flags.notice_key is key


def test_text_with_attachments_runs_the_agent_and_marks_them_ignored():
    agent_input, flags = ingest._plan_input(message("hi", 1), TARGET, CFG)
    assert agent_input.text == "hi" and flags.attachments_ignored and flags.notice_key is None


def test_shared_conversations_get_the_sender_prefix_and_the_input_is_capped():
    agent_input, _ = ingest._plan_input(message("x" * 500, kind=ConversationKind.GROUP), TARGET, CFG)
    assert agent_input.text.startswith("[sender: Ann]\n") and agent_input.truncated


def test_registrable_carries_ids_and_reply_data_but_never_text_or_names():
    registrable = ingest._registrable(message("secret text"))
    assert registrable.reply_data == REPLY_DATA
    assert (registrable.event_id, registrable.external_conversation_id) == ("e", "conv")
    assert "secret text" not in repr(registrable) and "Ann" not in repr(registrable)


def test_a_message_without_reply_reference_is_not_registrable():
    assert ingest._registrable(message(with_ref=False)) is None


def test_nul_and_lone_surrogates_are_dropped_from_the_agent_input():
    agent_input, _ = ingest._plan_input(message("a\u0000b\ud800c"), TARGET, CFG)
    assert agent_input.text == "abc"
