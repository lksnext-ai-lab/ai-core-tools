"""Scheduled maintenance of the input channel runtime (AD-7). The sweeps arrive with step_020.

``scheduling.input_channel_turns.input_channel_maintenance`` already calls :func:`run_maintenance` every minute; until
step_020 implements the sweeps it does nothing.
"""

from __future__ import annotations

from datetime import datetime


async def run_maintenance(now: datetime) -> None:
    """Run one maintenance pass at ``now`` (no-op until step_020)."""
    return
