"""Child process of the AC-14 multi-process test: calls ``services.input_channels.ingest.handle_inbound`` once.

Started by ``test_e2e_processes.py`` with a restricted environment. ``IC_INGEST_ARGS`` (JSON) carries the public id,
the request body (a Teams activity), the bearer token, the DBOS application version of the test session and two
file paths used to start every child at the same
moment: the child writes ``ready_path``, waits (bounded) for ``go_path`` to exist, then ingests.

Microsoft's side is the same simulation as in the webhook tests (``MicrosoftFake``, no real DNS or network); the
signing keys are generated per process, so the test passes the PUBLIC key sets of the process that signs the token. The event enqueuer is the REAL DBOS one, in its out-of-process form: a ``DBOSClient`` on the test
database that inserts the workflow with the production id, queue, workflow name and partition key, WITHOUT launching
any executor (this process never runs a workflow). ``is_available`` is answered True here because this process is
only an ingestion front: the executor is the test process.

Prints one JSON line ``{"status": <http status>, "outcome": <log outcome>}``. Exit codes: 0 = ingested, 3 = failed
(traceback on stderr).
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import sys
import time
import traceback
from datetime import UTC, datetime
from pathlib import Path


def _wait_for_go(go_path: str, timeout_s: float) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if Path(go_path).exists():
            return
        time.sleep(0.01)
    raise TimeoutError("the go signal never came")


async def _ingest(args: dict) -> dict:
    import pytest
    from db.database import SessionLocal
    from dbos import DBOSClient
    from scheduling.input_channel_turns import (
        TURN_QUEUE,
        workflow_timeout_seconds,
    )
    from services.input_channels import workflow_port
    from services.input_channels.ingest import build_raw_request, handle_inbound
    from utils.input_channels_config import get_input_channels_config

    from tests.support.connectors import teams_bot_fakes as tb
    from tests.support.dbos_runtime import _allow_database_host_lookups, dbos_config
    from tests.unit.connectors.conformance.env import make_env
    from tests.unit.connectors.conformance.kits.teams_bot import TeamsBotKit

    monkeypatch = pytest.MonkeyPatch()
    # Signing keys are generated per process: serve the PUBLIC keys of the process that signed the token.
    monkeypatch.setattr(tb, "bot_framework_jwks", lambda: args["bf_jwks"])
    monkeypatch.setattr(tb, "entra_jwks", lambda: args["entra_jwks"])
    env = make_env(monkeypatch)
    TeamsBotKit().install(env)
    _allow_database_host_lookups(monkeypatch)  # DBOS's psycopg3 connection resolves the database host in Python

    config = {**dbos_config(), "application_version": args["app_version"]}  # the version of the test session
    client = DBOSClient(system_database_url=config["system_database_url"])

    def enqueue(*, event_id, channel_id, event_key_hash, partition_key, notice) -> str:
        assert not notice and partition_key, "this test ingests one turn"
        workflow_id = workflow_port.workflow_id_for(channel_id, event_key_hash)
        client.enqueue(
            {
                "queue_name": TURN_QUEUE,
                "workflow_name": "input_channel_turn_workflow",
                "workflow_id": workflow_id,
                "queue_partition_key": partition_key,
                "app_version": config["application_version"],
                "workflow_timeout": workflow_timeout_seconds(),
            },
            event_id,
        )
        return workflow_id

    workflow_port.set_event_enqueuer(enqueue)
    monkeypatch.setattr(workflow_port, "is_available", lambda: True)

    body = json.dumps(args["payload"]).encode()
    raw = build_raw_request(
        method="POST",
        path=f"/public/v1/channels/{args['public_id']}/events",
        headers=[
            ("content-type", "application/json"),
            ("authorization", f"Bearer {args['token']}"),
        ],
        query={},
        body=body,
    )
    cfg = dataclasses.replace(get_input_channels_config(), enabled=True)
    Path(args["ready_path"]).write_text("ready")
    _wait_for_go(args["go_path"], args["go_timeout_s"])
    result = None
    for _ in range(3):  # a lock timeout is a retryable 503: the platform retries
        db = SessionLocal()
        try:
            result = await handle_inbound(
                db,
                public_id=args["public_id"],
                raw=raw,
                cfg=cfg,
                now=datetime.now(UTC),
                client_ip=args["client_ip"],
            )
        finally:
            db.close()
        if int(result.http_status) != 503:
            break
        await asyncio.sleep(0.2)
    assert result is not None
    return {"status": int(result.http_status), "outcome": result.outcome}


def main() -> None:
    try:
        out = asyncio.run(_ingest(json.loads(os.environ["IC_INGEST_ARGS"])))
        print(json.dumps(out), flush=True)
        os._exit(0)  # no executor threads to join: leave at once
    except BaseException:  # noqa: BLE001 - reported as exit code 3, never mistaken for an answer
        traceback.print_exc(file=sys.stderr)
        os._exit(3)


if __name__ == "__main__":
    main()
