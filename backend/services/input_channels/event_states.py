"""State machine of ``input_channel_event`` (AD-9): the only table of allowed transitions.

Every write is a compare-and-set on the expected state (``UPDATE ... WHERE status IN (...)``); a rowcount of 0
means the event moved on (or is gone) and the caller stops. A transition to a terminal state also clears
``pending_text``, ``pending_reply`` and ``reply_ref`` and sets ``finished_at`` in the same statement.
"""

from __future__ import annotations

from models import input_channel_runtime as m

QUEUED, RUNNING, REPLYING = m.STATUS_QUEUED, m.STATUS_RUNNING, m.STATUS_REPLYING
REPLIED, FAILED, UNKNOWN = m.STATUS_REPLIED, m.STATUS_FAILED, m.STATUS_UNKNOWN
DISCARDED, CANCELLED = m.STATUS_DISCARDED, m.STATUS_CANCELLED

ACTION_RUN_AGENT, ACTION_NOTICE = m.ACTION_RUN_AGENT, m.ACTION_NOTICE

TERMINAL: frozenset[str] = frozenset(m.EVENT_TERMINAL_STATUSES)
NON_TERMINAL: frozenset[str] = frozenset(m.EVENT_OPEN_STATUSES)
ALLOWED: dict[str, frozenset[str]] = m.EVENT_TRANSITIONS

# Only notices skip the agent (``queued -> replying``) and end ``discarded`` after being sent (BUSY).
_NOTICE_ONLY = frozenset({(QUEUED, REPLYING), (REPLYING, DISCARDED)})
# Only agent turns go through ``running``.
_RUN_ONLY = frozenset(
    {(QUEUED, RUNNING), (RUNNING, RUNNING), (RUNNING, REPLYING), (RUNNING, UNKNOWN)}
)


class InvalidTransitionError(ValueError):
    """A transition that is not in :data:`ALLOWED` (fixed message, no values)."""

    def __init__(self) -> None:
        super().__init__("invalid input channel event transition")

    def __reduce__(self):  # a no-argument __init__ would not unpickle from args=(message,)
        return (type(self), ())


def is_allowed(old: str, new: str, action: str | None = None) -> bool:
    """True when ``old -> new`` is listed; with ``action`` the notice-only / turn-only edges are enforced too."""
    if new not in ALLOWED.get(old, frozenset()):
        return False
    if action == ACTION_RUN_AGENT and (old, new) in _NOTICE_ONLY:
        return False
    return not (action == ACTION_NOTICE and (old, new) in _RUN_ONLY)


def assert_transition(old: str, new: str, action: str | None = None) -> None:
    """Raise :class:`InvalidTransitionError` unless ``old -> new`` is allowed (see :func:`is_allowed`)."""
    if not is_allowed(old, new, action):
        raise InvalidTransitionError


def sources_for(new: str) -> frozenset[str]:
    """Every state from which ``new`` may be reached (the ``expected`` set of a CAS to ``new``)."""
    return frozenset(old for old, targets in ALLOWED.items() if new in targets)
