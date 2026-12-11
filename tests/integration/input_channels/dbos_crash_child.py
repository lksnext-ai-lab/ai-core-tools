"""Child process of the crash recovery tests (AC-46): runs ONE turn under a real DBOS and dies with ``os._exit(1)``.

Started by ``test_dbos_recovery.py`` with the test's environment (``SQLALCHEMY_DATABASE_URI`` ...) and
``PYTHONPATH``. ``IC_CRASH_ARGS`` (JSON) carries ids and hashes only: ``event_id``, ``channel_id``,
``event_key_hash``, ``partition_key``, ``marks_path`` and ``crash`` (``"agent"``: inside the agent step;
``"after_store"``: right after the converted reply was written to the event, before DBOS records the step).

The simulated agent appends ``{"message", "conversation_id"}`` to ``marks_path`` before it does anything else. The
Bot Connector is never reached (the process dies before any send). Exit codes: 1 = the intended crash, 2 = nothing
crashed within the time limit, 3 = the child itself failed (traceback on stderr).
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import traceback

CRASH_EXIT = 1


def _mark(path: str, kwargs: dict) -> None:
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(
            json.dumps(
                {
                    "message": kwargs["message"],
                    "conversation_id": kwargs["conversation_id"],
                }
            )
            + "\n"
        )
        handle.flush()
        os.fsync(handle.fileno())


async def _run(args: dict) -> None:
    from dbos import DBOS
    from scheduling import periodic_agent_task
    from scheduling.input_channel_turns import (
        enqueue_event,
        register_input_channel_queues,
    )
    from services.input_channels import agent_turn, turn_processor

    from tests.support.dbos_runtime import dbos_config

    crash = args["crash"]

    class Agent:
        async def execute_agent_chat_with_file_refs(self, **kwargs):
            _mark(args["marks_path"], kwargs)
            if crash == "agent":
                os._exit(CRASH_EXIT)  # a real crash: no exception, no cleanup, the DBOS row stays PENDING
            return {"response": "agent answer", "files_data": []}

    agent_turn.AgentExecutionService = Agent
    turn_processor.start_typing = lambda *_a, **_k: None  # no Bot Connector here

    async def no_stop_typing(_handle) -> None:
        return None

    turn_processor.stop_typing = no_stop_typing
    if crash == "after_store":
        real_store = agent_turn.store_reply

        def store_then_die(*a, **k):
            real_store(*a, **k)
            os._exit(CRASH_EXIT)

        agent_turn.store_reply = store_then_die

    DBOS(config=dbos_config())
    DBOS.launch()
    await register_input_channel_queues()
    periodic_agent_task.initialize_dbos.started = True  # is_available(): this process runs DBOS
    await asyncio.to_thread(
        enqueue_event,
        event_id=args["event_id"],
        channel_id=args["channel_id"],
        event_key_hash=args["event_key_hash"],
        partition_key=args["partition_key"],
        notice=False,
    )
    await asyncio.sleep(90)  # the agent step kills the process long before this
    os._exit(2)


def main() -> None:
    try:
        asyncio.run(_run(json.loads(os.environ["IC_CRASH_ARGS"])))
    except BaseException:  # noqa: BLE001 - reported as exit code 3, never mistaken for the crash
        traceback.print_exc(file=sys.stderr)
        os._exit(3)


if __name__ == "__main__":
    main()
