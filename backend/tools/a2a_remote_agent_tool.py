"""LangChain tool for one A2A connection (plan.md AD-9, AD-10). No business logic: it delegates to
:class:`services.a2a_client.remote_call.RemoteAgentCall`.

Callers without a ``user_id`` (public API key, MCP) cannot send attached conversation files through the
``files`` argument; only files produced during the same turn are available to them (see ``RemoteAgentCall.run``).
"""

from __future__ import annotations

from typing import Any

from langchain_core.tools import BaseTool
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from services.a2a_client.remote_call import A2ATurnContext, RemoteAgentCall
from services.a2a_client.types import A2AConnectionSpec


class A2AToolInput(BaseModel):
    """Arguments of a tool whose connection does not send files."""

    model_config = ConfigDict(extra="forbid")

    message: str = Field(description="The message to send to the remote agent.")


class A2AToolInputWithFiles(BaseModel):
    """Arguments of a tool whose connection can send files."""

    model_config = ConfigDict(extra="forbid")

    message: str = Field(description="The message to send to the remote agent.")
    files: list[str] = Field(
        default_factory=list,
        description="Names or file ids of conversation files to send to the remote agent.",
    )


_SAFE_LOC = frozenset({"message", "files"})
_MAX_VALIDATION_ERRORS = 5


def _validation_message(exc: ValidationError) -> str:
    """The text the LLM gets for bad arguments: fixed wording only.

    Never echoes an input value or an argument name the model invented: unexpected arguments are reported as
    such, and a location element is shown only when it is ``message`` / ``files`` or a list index.
    """
    parts = []
    for err in exc.errors(include_input=False, include_url=False)[
        :_MAX_VALIDATION_ERRORS
    ]:
        if err.get("type") == "extra_forbidden":
            parts.append("unexpected argument")
            continue
        loc = ".".join(
            str(p) if isinstance(p, int) or p in _SAFE_LOC else "argument"
            for p in err.get("loc", ())
        )
        parts.append(f"{loc or 'input'}: {err.get('msg', 'invalid')}")
    return "Invalid arguments for this tool (" + "; ".join(parts) + ")."


class A2ARemoteAgentTool(BaseTool):
    """Calls one remote A2A agent. Async only."""

    name: str = "a2a_agent"
    description: str = "External agent (A2A)."
    args_schema: type[BaseModel] = A2AToolInput
    # Returns the validation problem to the LLM (a stale call with ``files`` on a no-files tool).
    handle_validation_error: Any = _validation_message
    spec: A2AConnectionSpec = Field(exclude=True, repr=False)
    turn: A2ATurnContext = Field(exclude=True, repr=False)
    call: RemoteAgentCall = Field(exclude=True, repr=False)

    def _run(self, *args: Any, **kwargs: Any) -> str:
        raise NotImplementedError("async only")

    async def _arun(self, message: str, files: list[str] | None = None) -> str:
        return await self.call.run(
            self.spec, self.turn, message, files or [], tool_name=self.name
        )


def make_tool(
    spec: A2AConnectionSpec,
    turn: A2ATurnContext,
    call: RemoteAgentCall,
    name: str,
    description: str,
) -> A2ARemoteAgentTool:
    """The tool for ``spec``; the argument schema follows ``spec.send_files_enabled``."""
    return A2ARemoteAgentTool(
        name=name,
        description=description,
        args_schema=A2AToolInputWithFiles if spec.send_files_enabled else A2AToolInput,
        spec=spec,
        turn=turn,
        call=call,
    )
