"""A2A delegation hop-limit helpers (AD-17, FR-15).

Deliberately free of any a2a-sdk import so every layer can use it.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

# Outgoing ``Message.metadata`` key carrying the hop count of the caller's turn.
A2A_HOP_METADATA_KEY = "mattin.ai/hop"
# ``user_context`` key under which the server stores the incoming hop.
A2A_HOP_CONTEXT_KEY = "a2a_hop"

# Valid hops are capped here; ``A2A_CLIENT_MAX_HOPS`` is itself capped below this.
MAX_HOP = 1000
# Returned for a hop key that is present but malformed: strictly above any valid
# (capped) hop and any configurable max, so the server's ``hop > max_hops`` check
# refuses it (fail safe) without special-casing.
A2A_HOP_MALFORMED = MAX_HOP + 1


def read_hop(metadata: Mapping[str, Any] | None) -> int:
    """Read the delegation hop count from message metadata.

    a2a-sdk 1.x stores ``Message.metadata`` as a protobuf ``Struct``, whose numbers
    come back as floats (``3`` -> ``3.0``), so finite integral floats are accepted.

    Args:
        metadata: The ``Message.metadata`` mapping (may be ``None``).

    Returns:
        0 when the metadata or the hop key is absent; the hop (capped at ``MAX_HOP``)
        when valid; ``A2A_HOP_MALFORMED`` (``MAX_HOP + 1``) when the key is present
        but not a non-negative finite integral number (bool, str, None, nan, inf,
        non-integral float, negative), so callers refuse it instead of treating a
        tampered value as hop 0.
    """
    if not isinstance(metadata, Mapping) or A2A_HOP_METADATA_KEY not in metadata:
        return 0
    return read_hop_value(metadata[A2A_HOP_METADATA_KEY])


def read_hop_value(value: Any) -> int:
    """Validate one hop value (as found under ``A2A_HOP_METADATA_KEY`` or ``A2A_HOP_CONTEXT_KEY``).

    Returns the hop (capped at ``MAX_HOP``) for a non-negative finite integral number, else
    ``A2A_HOP_MALFORMED`` (see :func:`read_hop`).
    """
    if isinstance(value, bool):
        return A2A_HOP_MALFORMED
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            return A2A_HOP_MALFORMED
        value = int(value)
    if not isinstance(value, int) or value < 0:
        return A2A_HOP_MALFORMED
    return min(value, MAX_HOP)
