"""DB-free pieces shared by the tool-authorization suites (``tests/integration/tool_authorization`` and
``tests/unit/tools/tool_authorization``): scripted model, fake-tool rig, policy constants and a log collector.

Nothing here touches the database, the app or the network.
"""
from __future__ import annotations

import logging
import threading
from typing import Any, List

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import StructuredTool
from pydantic import BaseModel

FAKE_TOOL = "fake_search"
DENIED_PREFIX = "Tool call not authorized by policy (ref: "

#: Base policy of the plan: unlisted tools are blocked and ``k`` may not exceed 5.
ENFORCE_POLICY = {
    "default": "deny", "mode": "enforce",
    "tools": {FAKE_TOOL: {"args": {"k": {"type": "range", "max": 5}}}},
}
OBSERVE_POLICY = {**ENFORCE_POLICY, "mode": "observe"}
#: Not accepted by the validator: written straight into the row (AC-13).
INVALID_POLICY = {"mode": "observe", "tools": {FAKE_TOOL: {"args": {"k": {"type": "bogus"}}}}}


class SearchArgs(BaseModel):
    k: int
    q: str = "x"


class QueryArgs(BaseModel):
    q: str


def tool_call(name: str, args: dict, call_id: str = "call_1") -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": call_id, "type": "tool_call"}])


class ScriptedModel(BaseChatModel):
    """Plays ``script`` message by message; records what each model call saw and the tools it was bound with."""

    script: List[Any]
    seen: List[Any] = []
    bound: List[Any] = []
    cursor: List[int] = [0]

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def bind_tools(self, tools, **kwargs):
        self.bound.append(list(tools))
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.seen.append(list(messages))
        i = self.cursor[0]
        self.cursor[0] += 1
        return ChatResult(generations=[ChatGeneration(message=self.script[min(i, len(self.script) - 1)])])

    def tool_messages(self) -> list[ToolMessage]:
        """Every ToolMessage the model received, across all its calls (de-duplicated)."""
        out, keys = [], set()
        for call in self.seen:
            for m in call:
                key = (getattr(m, "tool_call_id", None), str(getattr(m, "content", "")))
                if isinstance(m, ToolMessage) and key not in keys:
                    keys.add(key)
                    out.append(m)
        return out

    def denials(self) -> list[str]:
        return [m.content for m in self.tool_messages() if str(m.content).startswith(DENIED_PREFIX)]


def scripted(*script) -> ScriptedModel:
    return ScriptedModel(script=list(script), seen=[], bound=[], cursor=[0])


class Rig:
    """What the fakes saw. Appended from the app's event-loop / worker threads, read from the test thread."""

    def __init__(self) -> None:
        self.models: dict[int, ScriptedModel] = {}  # ai_service_id -> model
        self.fake_tools: dict[int, StructuredTool] = {}  # leaf agent_id -> tool
        self.executed: list[tuple[str, dict]] = []
        self.payloads: list[dict] = []
        self.real_persist = None  # set by the ``rig`` fixture
        self._cond = threading.Condition()

    def make_tool(self, name: str = FAKE_TOOL, schema=SearchArgs) -> StructuredTool:
        def run(**kwargs):
            self.executed.append((name, kwargs))
            return "tool-result"

        return StructuredTool.from_function(func=run, name=name, description="fake", args_schema=schema)

    def add_payload(self, payload: dict) -> None:
        with self._cond:
            self.payloads.append(payload)
            self._cond.notify_all()

    def wait_payloads(self, count: int, timeout: float = 15.0) -> list[dict]:
        with self._cond:
            assert self._cond.wait_for(lambda: len(self.payloads) >= count, timeout), (
                f"expected {count} metrics payload(s), got {len(self.payloads)}")
            return list(self.payloads)

    def settle(self, delay: float = 0.3) -> list[dict]:
        """Wait a little, to let a (wrong) second metrics write show up before asserting there is exactly one."""
        with self._cond:
            self._cond.wait(timeout=delay)
            return list(self.payloads)


class LogCollector(logging.Handler):
    """Every record of every logger (also the non-propagating project loggers), formatted with tracebacks."""

    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.lines: list[str] = []
        self.records: list[logging.LogRecord] = []
        self._fmt = logging.Formatter("%(name)s %(levelname)s %(message)s")

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.lines.append(self._fmt.format(record))
            self.records.append(record)
        except Exception:  # noqa: BLE001 - a formatting problem of someone else's record is not our failure
            pass

    def decision_lines(self) -> list[str]:
        return [ln for ln in self.lines if "tool_policy.decision" in ln]
