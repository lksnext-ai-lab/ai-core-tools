"""Hashes that identify external conversations and events without storing the provider's raw ids.

The provider controls the ids, so keys are the SHA-256 of a canonical JSON array (never a delimiter
concatenation, which would let crafted ids collide).
"""

from __future__ import annotations

import hashlib
import json

SHORT_HASH_LENGTH = 12


def _digest(parts: list[object]) -> str:
    encoded = json.dumps(parts, ensure_ascii=True, separators=(",", ":")).encode(
        "ascii"
    )
    return hashlib.sha256(encoded).hexdigest()


def conversation_key_hash(channel_id: int, external_id: str) -> str:
    """SHA-256 hex of ``[channel_id, external_id]``: the key of one external conversation of a channel."""
    return _digest([channel_id, external_id])


def event_key_hash(external_conversation_id: str, event_id: str) -> str:
    """SHA-256 hex of ``[external_conversation_id, event_id]``: unique per channel (idempotency key)."""
    return _digest([external_conversation_id, event_id])


def short_hash(value: str) -> str:
    """First 12 hex characters of a hash, safe to log (e.g. ``event_hash``)."""
    return value[:SHORT_HASH_LENGTH]
