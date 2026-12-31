"""Capture what every logger writes, at every level.

The project loggers do not propagate and their handlers filter by level, so ``caplog`` does not see all.
"""

import logging


def capture_all_logs(monkeypatch) -> list[str]:
    """Turn on DEBUG everywhere and return the list that receives each record, traceback included."""
    lines: list[str] = []
    formatter = logging.Formatter("%(name)s %(levelname)s %(message)s")
    original = logging.Logger.callHandlers

    def record_and_handle(logger, record):
        try:
            lines.append(formatter.format(record))
        except Exception:  # arguments that do not fit the message
            lines.append(f"{record.name} {record.msg!r} {record.args!r}")
        original(logger, record)

    monkeypatch.setattr(logging.Logger, "isEnabledFor", lambda _logger, _level: True)
    monkeypatch.setattr(logging.Logger, "callHandlers", record_and_handle)
    return lines
