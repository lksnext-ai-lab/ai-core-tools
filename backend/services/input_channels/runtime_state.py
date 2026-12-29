"""Process-wide runtime state of the input channels that application shutdown closes for good.

Shutdown closes the enqueue threads (``ingest_effects.close_enqueues``), the conversation guard's pool and the
turn workflows (``dispose_guard_engine(final=True)`` / ``turn_flow.cancel_running_workflows``). The next start-up,
and any test that ran a lifespan before, must reopen all of them: this one function is the single list.
"""

from __future__ import annotations

from services.input_channels import ingest_effects
from services.input_channels.conversation_guard import reopen_guard_engine


def reset_runtime_after_shutdown() -> None:
    """Start-up state: enqueues accepted, guard pool allowed, turn workflows allowed to run (not draining)."""
    ingest_effects.reopen_enqueues()
    reopen_guard_engine()  # also ends the draining of the turn workflows
