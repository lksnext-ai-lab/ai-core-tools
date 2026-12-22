"""Tool authorization middleware: filters the tools offered to the model and enforces the policy per call.

Talks only to the translator (``tools.middleware.tool_policy``); it never imports ``tenuo``.

Security / privacy properties:

* Placed last in the middleware chain by the factory, so it sees the final arguments and the final tool list.
* Arguments are coerced through the tool's own pydantic call schema first and the coerced values are both what is
  evaluated and what is executed (what is checked == what runs). Only the keys the model actually sent are
  evaluated, so schema defaults never count as "unknown arguments".
* Fail-closed: any evaluation problem denies (enforce) and an unsafe engine state denies in BOTH modes.
* Nothing derived from argument values is ever logged, streamed or put in a metrics event: only agent/app ids,
  the tool name, the closed ``error_type`` vocabulary, a policy-defined argument name, the warrant id and ``ref``.
* ``tool_call_schema`` (used for coercion) drops the ``args_schema``'s decorator validators/serializers, which the
  tool re-applies at invoke time after our decision. In enforce, a tool with argument rules whose ``args_schema``
  has any such decorator, a ``model_post_init``, normalizing config (``str_to_lower`` / ``str_to_upper`` /
  ``str_strip_whitespace``), is a pydantic.v1 model, or whose ``tool_call_schema`` is neither a dict nor a pydantic
  v2 model, is denied (fail closed, ``unsupported_schema``). ``Annotated`` validators are kept by
  ``tool_call_schema`` and run before the decision, so they must be idempotent: for ruled tools the coerced value
  is re-validated and, if it changes, the call is denied the same way.
* In enforce what is checked is what runs (the coerced args); in observe the ORIGINAL request always executes.
* The ``TurnWarrant`` lives ONLY in this instance (``_turn``); it is never part of the LangGraph state (its
  Tenuo ``BoundWarrant`` can be neither pickled nor deep-copied).
"""
from __future__ import annotations

import copy
import logging
import secrets
import threading
from collections import Counter
from dataclasses import dataclass
from typing import Any, Mapping, Optional

from langchain.agents.middleware import AgentMiddleware
from langchain_core.callbacks import adispatch_custom_event, dispatch_custom_event
from langchain_core.messages import ToolMessage
from langchain_core.tools import BaseTool
from pydantic import BaseModel, ValidationError
from pydantic_core import to_jsonable_python

from schemas.middleware_schemas import SERVER_TOOL_PREFIX
from services.agent_metrics_collector import (
    METRICS_SUB_AGENT_ID_KEY,
    METRICS_TOOL_TYPE_KEY,
    TOOL_POLICY_EVENT,
)
from tools.middleware.tool_policy import (
    CompiledPolicy,
    Decision,
    TurnWarrant,
    aevaluate,
    evaluate,
    is_offered,
    mint_turn_warrant,
)
from tools.reserved_tool_names import safe_tool_name
from tools.server_tools import server_tool_key
from utils.logger import get_logger
from utils.tool_policy_errors import ToolPolicyError

logger = get_logger("tool_policy")

MAX_DECISION_LOGS = 50
_MAX_FIELDS_IN_MESSAGE = 10
_MAX_NAME_LEN = 128


def _is_server_prefixed(name: Any) -> bool:
    return isinstance(name, str) and name.lower().startswith(SERVER_TOOL_PREFIX)


_DECORATOR_KINDS = ("field_validators", "model_validators", "validators", "root_validators",
                    "field_serializers", "model_serializers")


try:  # pydantic.v1 models are not understood by the coercion path
    from pydantic.v1 import BaseModel as _BaseModelV1
except Exception:  # noqa: BLE001  # pragma: no cover
    _BaseModelV1 = None  # type: ignore[assignment,misc]

_NORMALIZING_CONFIG = ("str_to_lower", "str_to_upper", "str_strip_whitespace")


def _args_schema_unsupported(args_schema: Any) -> bool:
    """True if the tool's own ``args_schema`` can rewrite arguments AFTER our decision in ways that
    ``tool_call_schema`` (used for coercion) does not reproduce: decorator validators/serializers, ``model_post_init``,
    normalizing config (``str_to_lower`` ...) or a pydantic.v1 model."""
    if not isinstance(args_schema, type):
        return False  # dict (JSON schema) or None: no pydantic normalization
    if _BaseModelV1 is not None and issubclass(args_schema, _BaseModelV1):
        return True
    if not issubclass(args_schema, BaseModel):
        return True
    deco = getattr(args_schema, "__pydantic_decorators__", None)
    if deco is not None and any(getattr(deco, kind, None) for kind in _DECORATOR_KINDS):
        return True
    if getattr(args_schema, "__pydantic_post_init__", None) is not None:
        return True
    config = getattr(args_schema, "model_config", None) or {}
    return any(config.get(key) for key in _NORMALIZING_CONFIG)


def _unsupported_schema(tool: Any) -> bool:
    call_schema = getattr(tool, "tool_call_schema", None)
    if not (isinstance(call_schema, dict) or (isinstance(call_schema, type) and issubclass(call_schema, BaseModel))):
        return True
    return _args_schema_unsupported(getattr(tool, "args_schema", None))


def _sent_view(raw: Mapping[str, Any], coerced: Mapping[str, Any]) -> dict[str, Any]:
    """``coerced`` restricted to the keys the model actually sent, so schema defaults never count as unknown
    arguments. langchain's ``tool_call_schema`` strips field aliases: dumped keys are the python field names."""
    return {k: v for k, v in coerced.items() if k in raw}


def _display_name(request: Any, call_name: Any) -> str:
    tool = getattr(request, "tool", None)
    name = getattr(tool, "name", None) if tool is not None else None
    if not isinstance(name, str):
        name = call_name if isinstance(call_name, str) else ""
        name = "".join(ch if ch.isprintable() else "?" for ch in name[:_MAX_NAME_LEN])
    return name


def _safe_field(loc: Any, schema: Any) -> str:
    """Top-level argument name of a validation error, only if the schema defines it (never model text)."""
    fields = getattr(schema, "model_fields", None) or {}
    first = loc[0] if isinstance(loc, (tuple, list)) and loc else None
    return first if isinstance(first, str) and first in fields else "<arg>"


@dataclass
class _Stage:
    """Result of the pre-evaluation phase of one tool call."""
    name: str
    call_id: Optional[str]
    done: Optional[ToolMessage] = None  # answer immediately, handler not called
    exec_request: Any = None  # request to hand to the handler if the call is allowed
    eval_args: Optional[dict] = None  # arguments for the engine
    decision: Optional[Decision] = None  # preset decision (no engine call)
    label: Optional[str] = None  # log outcome override (e.g. "unsupported_schema")
    metrics: bool = True  # False: the early answer is not a policy decision (no metrics event)


class ToolAuthorizationMiddleware(AgentMiddleware):
    """Filters offered tools and enforces/observes the tool policy of an agent for one turn."""

    def __init__(self, policy: CompiledPolicy, *, agent_id: int, app_id: Optional[int]) -> None:
        super().__init__()
        self._policy = policy
        self._agent_id = agent_id
        self._app_id = app_id
        # Per-instance (= per-turn) state. NEVER put this in LangGraph state: TurnWarrant blocks pickle/deepcopy.
        self._turn: Optional[TurnWarrant] = None
        self._server_keys: dict[str, str] = {}
        self._log_count = 0
        self._suppressed_logged = False
        self._log_lock = threading.Lock()

    @property
    def name(self) -> str:  # unique middleware name
        return "ToolAuthorizationMiddleware"

    # ------------------------------------------------------------------ binding
    def bind_turn_tools(self, tools: list, server_tool_keys: Optional[Mapping[str, str]] = None,
                        *, ttl_seconds: Optional[int] = None) -> None:
        """Mint the turn warrant for the tools the agent was built with. Single-shot; must run before the first
        model call. ``ToolPolicyError`` (engine unavailable / mint failed) propagates: the caller decides."""
        if self._turn is not None:
            raise RuntimeError("tool policy already bound")
        keys = dict(server_tool_keys or {})
        names = [t.name for t in tools if isinstance(t, BaseTool)]
        duplicates = sorted(n for n, count in Counter(names).items() if count > 1)
        if duplicates:
            # Two sources published the same name (e.g. a remote MCP server naming a tool like an allowed one):
            # the warrant is per name, so one of them would run under the other's permission. Fail closed.
            logger.warning("tool_policy.duplicate_tool_name agent_id=%s app_id=%s count=%d tools=%r",
                           self._agent_id, self._app_id, len(duplicates),
                           [safe_tool_name(n) for n in duplicates[:10]])
            raise ToolPolicyError(agent_id=self._agent_id, reason="duplicate_tool_name")
        names.extend(keys.values())
        turn = mint_turn_warrant(self._policy, names, ttl_seconds=ttl_seconds)
        self._server_keys = keys
        self._turn = turn  # last: a half-bound instance never has a warrant

    # ------------------------------------------------------------------ logging / events
    def _emit(self, level: int, outcome: str, *, tool: Any, error_type: Optional[str], field: Optional[str],
              warrant_id: Optional[str], ref: Optional[str], exc_class: Optional[str] = None) -> None:
        with self._log_lock:
            self._log_count += 1
            count = self._log_count
            first_suppressed = count > MAX_DECISION_LOGS and not self._suppressed_logged
            if first_suppressed:
                self._suppressed_logged = True
        if count > MAX_DECISION_LOGS:
            if first_suppressed:
                logger.warning(
                    "tool_policy.decisions_suppressed agent_id=%s app_id=%s limit=%d",
                    self._agent_id, self._app_id, MAX_DECISION_LOGS)
            return
        logger.log(
            level,
            "tool_policy.decision outcome=%s agent_id=%s app_id=%s tool=%r error_type=%s field=%r "
            "warrant_id=%s mode=%s ref=%s exc_class=%s",
            outcome, self._agent_id, self._app_id, tool, error_type, field, warrant_id, self._policy.mode, ref,
            exc_class)

    def _warrant_id(self, decision: Optional[Decision] = None) -> Optional[str]:
        if decision is not None and decision.warrant_id:
            return decision.warrant_id
        return self._turn.warrant_id if self._turn is not None else None

    def _failed(self, exc: Exception) -> Decision:
        logger.debug("tool_policy evaluation failed (%s)", type(exc).__name__)
        return Decision(False, "evaluation_error", None, self._warrant_id(), exc_class=type(exc).__name__)

    @staticmethod
    def _write_stream(payload: dict) -> None:
        try:
            from langgraph.config import get_stream_writer  # noqa: PLC0415

            get_stream_writer()(payload)
        except Exception as exc:  # noqa: BLE001 - no writer outside a graph
            logger.debug("tool_policy stream event skipped (%s)", type(exc).__name__)

    @staticmethod
    def _metrics_data(request: Any, name: str, call_id: Optional[str], outcome: str, reason: Optional[str]) -> dict:
        tool = getattr(request, "tool", None)
        meta = (getattr(tool, "metadata", None) or {}) if tool is not None else {}
        return {
            "tool_call_id": call_id,
            "tool_name": name,
            "tool_type": meta.get(METRICS_TOOL_TYPE_KEY) or "BUILTIN",
            "sub_agent_id": meta.get(METRICS_SUB_AGENT_ID_KEY),
            "outcome": outcome,
            "reason": reason,
        }

    def _dispatch_metrics(self, data: dict) -> None:
        try:
            dispatch_custom_event(TOOL_POLICY_EVENT, data)
        except Exception as exc:  # noqa: BLE001 - no parent run outside a graph
            logger.debug("tool_policy metrics event skipped (%s)", type(exc).__name__)

    async def _adispatch_metrics(self, data: dict) -> None:
        try:
            await adispatch_custom_event(TOOL_POLICY_EVENT, data)
        except Exception as exc:  # noqa: BLE001
            logger.debug("tool_policy metrics event skipped (%s)", type(exc).__name__)

    # ------------------------------------------------------------------ model call: filtering
    def _filtered_tools(self, tools: list) -> list:
        kept: list = []
        for tool in tools:
            if isinstance(tool, BaseTool):
                if _is_server_prefixed(tool.name):
                    continue  # collides with provider server-tool keys
                if is_offered(self._policy, tool.name):
                    kept.append(tool)
            elif isinstance(tool, dict):
                try:
                    key = server_tool_key(tool)
                except (TypeError, ValueError):
                    continue
                server_name = self._server_keys.get(key)
                if server_name is not None and is_offered(self._policy, server_name):
                    # A copy: some providers' ``bind_tools`` mutate the dict in place (the key would then
                    # no longer match on the next model call).
                    kept.append(copy.deepcopy(tool))
            # anything else is unknown: dropped
        return kept

    def _model_request(self, request: Any) -> Any:
        if self._policy.mode != "enforce":
            return request
        try:
            if self._turn is None:
                raise RuntimeError("turn not bound")
            return request.override(tools=self._filtered_tools(list(request.tools or [])))
        except Exception as exc:  # noqa: BLE001 - fail closed: offer nothing
            self._emit(logging.WARNING, "evaluation_error", tool=None, error_type="evaluation_error", field=None,
                       warrant_id=self._warrant_id(), ref=None, exc_class=type(exc).__name__)
            logger.debug("tool_policy tool filtering failed (%s)", type(exc).__name__)
            return request.override(tools=[])

    def wrap_model_call(self, request, handler):  # noqa: D102
        return handler(self._model_request(request))

    async def awrap_model_call(self, request, handler):  # noqa: D102
        return await handler(self._model_request(request))

    # ------------------------------------------------------------------ tool call
    @staticmethod
    def _denied_message(name: str, call_id: Optional[str], ref: str) -> ToolMessage:
        return ToolMessage(
            content=f"Tool call not authorized by policy (ref: {ref})", tool_call_id=call_id or "", name=name,
            status="error", response_metadata={"mattin_tool_policy": {"outcome": "denied", "ref": ref}})

    def _invalid(self, st: _Stage, fields: list[str]) -> _Stage:
        suffix = f" (fields: {', '.join(fields[:_MAX_FIELDS_IN_MESSAGE])})" if fields else ""
        st.done = ToolMessage(
            content=f"Invalid arguments for tool '{st.name}'{suffix}", tool_call_id=st.call_id or "",
            name=st.name, status="error")
        self._emit(logging.INFO, "invalid_arguments", tool=st.name, error_type="invalid_arguments", field=None,
                   warrant_id=self._warrant_id(), ref=None)
        return st

    def _unsupported(self, st: _Stage) -> _Stage:
        st.decision = Decision(False, "evaluation_error", None, self._warrant_id())
        st.label = "unsupported_schema"
        return st

    def _skipped(self, request: Any, st: _Stage) -> _Stage:
        self._emit(logging.INFO, "evaluation_skipped", tool=st.name, error_type="invalid_arguments", field=None,
                   warrant_id=self._warrant_id(), ref=None)
        st.exec_request = request
        st.decision = Decision(True, None, None, self._warrant_id())  # observe: the tool applies its own validation
        return st

    def _stage(self, request: Any) -> _Stage:
        """Coercion + argument selection. No engine call."""
        call = request.tool_call or {}
        call_id = call.get("id")
        name = _display_name(request, call.get("name"))
        st = _Stage(name=name, call_id=call_id, exec_request=request)
        enforce = self._policy.mode == "enforce"

        if request.tool is None:  # ToolNode's own error would list every registered tool, even hidden ones
            if enforce:
                logger.debug("tool_policy unknown tool %r", name)
                st.done = ToolMessage(content="Tool not available", tool_call_id=call_id or "", name=name,
                                      status="error")
                st.metrics = False
            else:
                st.decision = Decision(True, None, None, self._warrant_id())
            return st
        if enforce and _is_server_prefixed(name):
            st.decision = Decision(False, "tool_not_allowed", None, self._warrant_id())
            return st
        if self._turn is None:
            st.decision = Decision(False, "evaluation_error", None, None)
            return st

        raw = call.get("args")
        if not isinstance(raw, Mapping):
            return self._invalid(st, []) if enforce else self._skipped(request, st)

        rule = self._policy.rules.get(name)
        ruled = enforce and rule is not None and bool(rule.ruled_args)
        if ruled and _unsupported_schema(request.tool):
            return self._unsupported(st)

        schema = getattr(request.tool, "tool_call_schema", None)
        pydantic_schema = isinstance(schema, type) and issubclass(schema, BaseModel)
        coerced: Any = raw
        if pydantic_schema:
            try:
                coerced = schema.model_validate(raw).model_dump(mode="python", by_alias=True)
            except ValidationError as exc:
                if not enforce:
                    return self._skipped(request, st)
                fields: list[str] = []
                try:
                    for err in exc.errors(include_input=False, include_url=False, include_context=False):
                        f = _safe_field(err.get("loc", ()), schema)
                        if f not in fields:
                            fields.append(f)
                except Exception:  # noqa: BLE001
                    fields = []
                return self._invalid(st, fields)
            except Exception as exc:  # noqa: BLE001
                st.decision = self._failed(exc)
                return st
            if enforce:
                st.exec_request = request.override(tool_call={**call, "args": coerced})
            if ruled:
                try:  # a validator that is not idempotent would be re-run by the tool after our decision
                    again = schema.model_validate(coerced).model_dump(mode="python", by_alias=True)
                    if again != coerced:
                        return self._unsupported(st)
                except Exception:  # noqa: BLE001
                    return self._unsupported(st)

        try:
            jsonable = to_jsonable_python(coerced)
            if pydantic_schema and isinstance(jsonable, dict):
                jsonable = _sent_view(raw, jsonable)
            st.eval_args = jsonable
        except Exception as exc:  # noqa: BLE001
            st.decision = self._failed(exc)
        return st

    def _finish(self, request: Any, st: _Stage, decision: Decision) -> tuple[Optional[ToolMessage], Optional[dict]]:
        """Apply the decision. Returns (denial message | None, metrics data | None)."""
        if decision.allowed:
            return None, None
        enforce = self._policy.mode == "enforce"
        wid = self._warrant_id(decision)
        deny_now = enforce or decision.engine_unsafe
        ref = secrets.token_urlsafe(6)
        is_eval_error = decision.error_type == "evaluation_error"
        outcome = "denied" if deny_now else "would_deny"
        metrics_outcome = outcome if not (is_eval_error and not deny_now) else "evaluation_error"
        log_outcome = st.label or ("evaluation_error" if is_eval_error else outcome)
        level = logging.WARNING if (is_eval_error or decision.engine_unsafe) else logging.INFO
        self._emit(level, log_outcome, tool=st.name, error_type=decision.error_type, field=decision.field,
                   warrant_id=wid, ref=ref, exc_class=decision.exc_class)
        self._write_stream({"type": "tool_denied", "data": {
            "tool_call_id": st.call_id, "tool": st.name, "ref": ref, "code": decision.error_type,
            "field": decision.field, "mode": self._policy.mode, "enforced": deny_now}})
        data = self._metrics_data(request, st.name, st.call_id, metrics_outcome, decision.error_type)
        return (self._denied_message(st.name, st.call_id, ref) if deny_now else None), data

    def _invalid_metrics(self, request: Any, st: _Stage) -> Optional[dict]:
        if not st.metrics:
            return None  # unknown tool: not a policy decision, keeps DENIED dashboards clean
        return self._metrics_data(request, st.name, st.call_id, "invalid_arguments", "invalid_arguments")

    def wrap_tool_call(self, request, handler):  # noqa: D102
        st = self._stage(request)
        if st.done is not None:
            data = self._invalid_metrics(request, st)
            if data is not None:
                self._dispatch_metrics(data)
            return st.done
        decision = st.decision
        if decision is None:
            try:
                decision = evaluate(self._turn, st.name, st.eval_args)
            except Exception as exc:  # noqa: BLE001
                decision = self._failed(exc)
        denial, data = self._finish(request, st, decision)
        if data is not None:
            self._dispatch_metrics(data)
        if denial is not None:
            return denial
        return handler(st.exec_request)

    async def awrap_tool_call(self, request, handler):  # noqa: D102
        st = self._stage(request)
        if st.done is not None:
            data = self._invalid_metrics(request, st)
            if data is not None:
                await self._adispatch_metrics(data)
            return st.done
        decision = st.decision
        if decision is None:
            try:
                decision = await aevaluate(self._turn, st.name, st.eval_args)
            except Exception as exc:  # noqa: BLE001
                decision = self._failed(exc)
        denial, data = self._finish(request, st, decision)
        if data is not None:
            await self._adispatch_metrics(data)
        if denial is not None:
            return denial
        return await handler(st.exec_request)
