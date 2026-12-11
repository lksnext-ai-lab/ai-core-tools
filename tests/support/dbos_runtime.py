"""A real DBOS runtime for integration tests (common rule 10) and read helpers of its system tables.

``dbos_runtime`` launches DBOS against the TEST database (its ``dbos`` schema), registers the input channel queues
and the maintenance schedule with ``register_input_channel_queues()`` (the real registration, the workflows and
steps being the production ones) and destroys DBOS in the teardown: no test leaves DBOS launched. No scheduled-task
schedule is applied. The ``dbos.workflow_status`` / ``dbos.operation_outputs`` helpers read the tables through
reflected SQLAlchemy Core objects (no raw SQL).
"""

from __future__ import annotations

import _socket
import asyncio
import os
import socket
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from sqlalchemy import MetaData, Table, create_engine, delete, select
from sqlalchemy.engine import Engine, make_url

TERMINAL_WORKFLOW_STATUSES = frozenset(
    {"SUCCESS", "ERROR", "CANCELLED", "MAX_RECOVERY_ATTEMPTS_EXCEEDED"}
)
WORKFLOW_PREFIX = "input-channel-event-"
SCHEDULE_PREFIX = "sched-input-channel-maintenance-"
VERSION_ENV = "IC_TEST_DBOS_APP_VERSION"

_state: dict[str, Any] = {"engine": None, "tables": None}


def _engine() -> Engine:
    if _state["engine"] is None:
        _state["engine"] = create_engine(
            os.environ["SQLALCHEMY_DATABASE_URI"], pool_size=2
        )
    return _state["engine"]


def _tables() -> tuple[Table, Table]:
    if _state["tables"] is None:
        metadata = MetaData()
        metadata.reflect(
            _engine(), schema="dbos", only=["workflow_status", "operation_outputs"]
        )
        _state["tables"] = (
            metadata.tables["dbos.workflow_status"],
            metadata.tables["dbos.operation_outputs"],
        )
    return _state["tables"]


def workflow_rows(prefix: str = WORKFLOW_PREFIX) -> list[dict[str, Any]]:
    """Every ``dbos.workflow_status`` row whose id starts with ``prefix`` (all columns, oldest first)."""
    status, _ = _tables()
    with _engine().connect() as conn:
        rows = conn.execute(
            select(status)
            .where(status.c.workflow_uuid.like(prefix + "%"))
            .order_by(status.c.created_at)
        )
        return [dict(row._mapping) for row in rows]


def operation_rows(prefix: str = WORKFLOW_PREFIX) -> list[dict[str, Any]]:
    """Every ``dbos.operation_outputs`` row of the workflows whose id starts with ``prefix``."""
    _, outputs = _tables()
    with _engine().connect() as conn:
        rows = conn.execute(
            select(outputs)
            .where(outputs.c.workflow_uuid.like(prefix + "%"))
            .order_by(outputs.c.workflow_uuid, outputs.c.function_id)
        )
        return [dict(row._mapping) for row in rows]


def workflow_status_of(workflow_id: str) -> str | None:
    rows = workflow_rows(workflow_id)
    return rows[0]["status"] if rows else None


def wait_for_workflow(workflow_id: str, timeout_s: float = 30.0) -> str:
    """Block until the workflow reaches a final status and return it (``TimeoutError`` otherwise)."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        status = workflow_status_of(workflow_id)
        if status in TERMINAL_WORKFLOW_STATUSES:
            return status
        time.sleep(0.05)
    raise TimeoutError(
        f"workflow {workflow_id} did not finish in {timeout_s} s (last: {workflow_status_of(workflow_id)})"
    )


def wait_until(predicate, timeout_s: float = 30.0, what: str = "condition") -> None:
    """Poll ``predicate`` every 50 ms until it is true."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    raise TimeoutError(f"{what} not reached in {timeout_s} s")


def table_rows(table: str, prefix: str = WORKFLOW_PREFIX) -> list[dict[str, Any]]:
    """Every row of a ``dbos`` table keyed by ``workflow_uuid`` (events, notifications' destination, streams) whose
    workflow id starts with ``prefix``; ``[]`` when this DBOS version has no such table."""
    metadata = MetaData()
    try:
        metadata.reflect(_engine(), schema="dbos", only=[table])
    except Exception:  # noqa: BLE001 - the table does not exist in this DBOS version
        return []
    tbl = metadata.tables[f"dbos.{table}"]
    column = tbl.c.workflow_uuid if "workflow_uuid" in tbl.c else tbl.c.destination_uuid
    with _engine().connect() as conn:
        return [dict(r._mapping) for r in conn.execute(select(tbl).where(column.like(prefix + "%")))]


def purge_workflows(prefix: str = WORKFLOW_PREFIX) -> None:
    """Delete the rows of the workflows of the tests (outputs first: the foreign key may not cascade)."""
    status, outputs = _tables()
    with _engine().begin() as conn:
        conn.execute(delete(outputs).where(outputs.c.workflow_uuid.like(prefix + "%")))
        conn.execute(delete(status).where(status.c.workflow_uuid.like(prefix + "%")))


def _allow_database_host_lookups(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let the test database host resolve while a test blocks real DNS (the connector ``ConformanceEnv`` does).

    DBOS connects with psycopg 3, which resolves host names in Python (``socket.getaddrinfo``); libpq-based
    connections (psycopg2) never reach that function. Only the database host is let through, to the C resolver; any
    other lookup still goes to whatever is installed (the blocker).
    """
    host = make_url(os.environ["SQLALCHEMY_DATABASE_URI"]).host
    installed = socket.getaddrinfo

    def getaddrinfo(name, *args, **kwargs):
        if name == host:
            return _socket.getaddrinfo(name, *args, **kwargs)
        return installed(name, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)


def session_application_version() -> str:
    """The DBOS ``application_version`` of this test session: one per pytest session (``test-input-channels-<uuid8>``),
    so a workflow stranded in the shared test database by another or an earlier session is never dequeued or recovered
    here. Exported in the environment so the child processes of a test (crash recovery) join the same version."""
    version = os.environ.get(VERSION_ENV)
    if not version:
        version = f"test-input-channels-{uuid.uuid4().hex[:8]}"
        os.environ[VERSION_ENV] = version
    return version


def dbos_config() -> dict[str, Any]:
    return {
        "name": "mattin-ai-test-input-channels",
        "application_version": session_application_version(),
        "system_database_url": os.environ["SQLALCHEMY_DATABASE_URI"],
        "run_admin_server": False,
        "enable_otlp": False,
    }


async def launch_dbos_in_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    """The production shape: DBOS launched from the lifespan INSIDE the running loop, which then also runs the
    async workflows. Stop it with ``periodic_agent_task.shutdown_dbos()`` (what the lifespan calls)."""
    from dbos import DBOS
    from scheduling import periodic_agent_task
    from scheduling.input_channel_turns import register_input_channel_queues

    _state["tables"] = None
    _allow_database_host_lookups(monkeypatch)
    DBOS(config=dbos_config())
    DBOS.launch()
    await register_input_channel_queues()
    monkeypatch.setattr(
        periodic_agent_task.initialize_dbos, "started", True, raising=False
    )


@contextmanager
def running_dbos(monkeypatch: pytest.MonkeyPatch, *, purge_first: bool = True) -> Iterator[None]:
    """DBOS launched on the test database with the input channel queues registered; destroyed afterwards.

    Launching also recovers every ``PENDING`` workflow of the ``local`` executor left in the database (what a crash
    recovery test relies on): the contextmanager form lets a test launch it at the moment it chooses. By default
    the rows of earlier runs are purged first and again at teardown (event workflows and maintenance schedule runs);
    a crash recovery test passes ``purge_first=False`` because the workflow it wants recovered is already there.
    """
    from dbos import DBOS
    from scheduling import periodic_agent_task
    from scheduling.input_channel_turns import register_input_channel_queues

    _state["tables"] = None
    _allow_database_host_lookups(monkeypatch)
    if purge_first:
        purge_workflows()
        purge_workflows(SCHEDULE_PREFIX)
    DBOS(config=dbos_config())
    DBOS.launch()
    # The registration is async and DBOS makes the calling loop use its own thread pool as default executor, so
    # (as in the application) the loop must outlive it: closing it would shut DBOS's pool down. It stops after
    # ``DBOS.destroy()``.
    loop = asyncio.new_event_loop()
    loop_thread = threading.Thread(
        target=loop.run_forever, name="dbos-test-registration", daemon=True
    )
    loop_thread.start()
    try:
        asyncio.run_coroutine_threadsafe(register_input_channel_queues(), loop).result(
            60
        )
        # ``workflow_port.is_available`` asks ``dbos_running()``: this process now runs DBOS.
        monkeypatch.setattr(
            periodic_agent_task.initialize_dbos, "started", True, raising=False
        )
        yield
    finally:
        DBOS.destroy()
        loop.call_soon_threadsafe(loop.stop)
        loop_thread.join(10)
        loop.close()
        try:
            purge_workflows()
            purge_workflows(SCHEDULE_PREFIX)
        finally:
            _state["tables"] = None
            engine, _state["engine"] = _state["engine"], None
            if engine is not None:
                engine.dispose()


@pytest.fixture
def dbos_runtime(test_engine, monkeypatch) -> Iterator[None]:
    """DBOS launched on the test database with the input channel queues registered; destroyed afterwards."""
    with running_dbos(monkeypatch):
        yield
