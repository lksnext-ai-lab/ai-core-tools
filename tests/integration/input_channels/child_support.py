"""What the child-process tests share: the repository root and the environment a child gets.

A child receives an explicit list of variables (interpreter, test database, the application's required settings and
the DBOS application version of this test session), never the whole environment of the test run (which may hold API
keys of a developer's shell) and no prefix passthrough.
"""

from __future__ import annotations

import os
from pathlib import Path

from tests.support.dbos_runtime import VERSION_ENV, session_application_version

REPO = Path(__file__).resolve().parents[3]

CHILD_ENV_KEYS = (
    "PATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "TMPDIR",
    "VIRTUAL_ENV",
    "SQLALCHEMY_DATABASE_URI",
    "SECRET_KEY",
    "AICT_LOGIN",
    "AICT_OMNIADMINS",
    "AICT_MODE",
    "FRONTEND_URL",
    "DBOS_ENABLED",
)


def child_environment() -> dict[str, str]:
    """The explicit environment of a child process, plus ``PYTHONPATH`` for ``backend`` and the repository."""
    session_application_version()  # exported to os.environ: the child joins this session's DBOS version
    env = {k: os.environ[k] for k in (*CHILD_ENV_KEYS, VERSION_ENV) if k in os.environ}
    env["PYTHONPATH"] = os.pathsep.join([str(REPO / "backend"), str(REPO)])
    env["LANGSMITH_TRACING"] = "false"
    return env
