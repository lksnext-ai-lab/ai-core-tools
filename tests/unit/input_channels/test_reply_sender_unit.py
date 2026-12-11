"""Reply sender pieces that need no database (step_018)."""

from types import SimpleNamespace

import pytest
from services.input_channels import error_codes
from services.input_channels import event_states as states

# ------------------------------------------------------------------ reply sender pieces without a database


def test_an_unknown_notice_key_is_a_terminal_failure_not_a_value_error():
    from services.input_channels import reply_sender

    event = SimpleNamespace(
        action=states.ACTION_NOTICE, notice_key="no_such_key", correlation_id="c"
    )
    assert reply_sender._text_of(event, 0, "en") is None


def test_exhausted_retries_compare_only_service_codes():
    from services.input_channels.reply_sender import exhausted_error_code

    assert exhausted_error_code(error_codes.PROVIDER_THROTTLED) == "PROVIDER_THROTTLED"
    assert exhausted_error_code("anything else") == "PROVIDER_UNAVAILABLE"


@pytest.mark.asyncio
async def test_deliver_classifies_unexpected_exceptions_as_terminal_and_timeouts_as_unknown():
    from connectors.core.inbound_types import ReplyStatus
    from services.input_channels import reply_sender

    class Provider:
        def __init__(self, error):
            self.error = error

        def restore_reply_reference(self, scope, data):
            return "ref"

        async def send_reply(self, settings, scope, ref, text):
            raise self.error

    def attempt(error):
        runtime = SimpleNamespace(provider=Provider(error), scope=None, settings=None)
        return reply_sender._Attempt(runtime, {}, "text")

    failed = await reply_sender._deliver(attempt(TypeError("scope mismatch")))
    assert (failed.status, failed.error_code.value) == (
        ReplyStatus.FAILED,
        "INTERNAL_ERROR",
    )
    unknown = await reply_sender._deliver(attempt(TimeoutError()))
    assert (unknown.status, unknown.error_code.value) == (
        ReplyStatus.UNKNOWN,
        "TIMEOUT_AFTER_SEND",
    )
