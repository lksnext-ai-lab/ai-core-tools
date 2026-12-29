"""Key derivation of the conversation guard (stable across processes and releases)."""

from __future__ import annotations

from services.input_channels.conversation_guard import guard_key
from services.input_channels.hashing import conversation_key_hash


def test_guard_key_is_pinned_signed_64_bit_and_stable():
    assert (
        guard_key(conversation_key_hash(7, "19:abc@thread.v2")) == 2859602786625167893
    )
    assert guard_key("0" * 64) == -2358587908066733671


def test_guard_key_fits_a_signed_bigint_and_differs_per_conversation():
    keys = {guard_key(conversation_key_hash(1, f"c{i}")) for i in range(200)}
    assert len(keys) == 200
    assert all(-(2**63) <= k < 2**63 for k in keys)
