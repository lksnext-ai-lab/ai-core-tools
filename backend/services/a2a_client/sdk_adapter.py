"""The only module that imports ``a2a.*`` (plan.md AD-2, AD-8; SDK findings S-1..S-13).

Layout: pure converters / fold / exception mapping first, then the I/O class
``A2ASdkAdapter``. A future SDK bump touches this file and the contract tests only.

Never log or return SDK/httpx exception text or URLs: they can carry a query-string API key.
Only the stable error code and ``type(exc).__name__`` leave this module.
"""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import json
import os
import uuid
from collections.abc import AsyncIterator, Iterable, Iterator
from contextlib import aclosing, asynccontextmanager, contextmanager, suppress
from typing import Any

import anyio
import httpx

# The SDK's OpenTelemetry spans record exception text, which embeds request URLs (and a query-string
# API key). Must be set before the first ``a2a`` import; ``setdefault`` keeps an explicit operator choice.
os.environ.setdefault("OTEL_INSTRUMENTATION_A2A_SDK_ENABLED", "false")
from a2a.client import (
    ClientCallContext,
    ClientCallInterceptor,
    ClientConfig,
    ClientFactory,
)
from a2a.client.card_resolver import parse_agent_card
from a2a.client.errors import A2AClientTimeoutError
from a2a.client.interceptors import AfterArgs, BeforeArgs
from a2a.types.a2a_pb2 import (
    AgentCard,
    AgentInterface,
    CancelTaskRequest,
    GetExtendedAgentCardRequest,
    GetTaskRequest,
    Message,
    Part,
    Role,
    SendMessageConfiguration,
    SendMessageRequest,
    StreamResponse,
    TaskState,
)
from a2a.utils.errors import A2AError, InvalidParamsError, TaskNotFoundError
from google.protobuf.json_format import MessageToDict, ParseDict, ParseError
from pydantic import ValidationError
from services.a2a_client.errors import A2AClientAppError, A2AErrorCode, RemoteCallError
from services.a2a_client.http import (
    HttpClientFactory,
    ResponseTooLargeError,
    UnsupportedContentEncodingError,
    auth_config_is_invalid,
    auth_headers,
)
from services.a2a_client.types import (
    SUPPORTED_BINDINGS,
    A2AConnectionSpec,
    AgentCardInfo,
    CardInterface,
    CardSecurityScheme,
    CardSkill,
    ConnectionAuth,
    OutgoingMessage,
    ProbeResult,
    RemoteFilePart,
    RemoteOutcome,
    RemoteState,
)
from utils.a2a_client_config import A2AClientConfig
from utils.a2a_hops import A2A_HOP_METADATA_KEY
from utils.logger import get_logger
from utils.ssrf_guard import FetchError, FetchUnresolvableError, SsrfBlockedError

logger = get_logger(__name__)

# Per-call stream limits: a remote cannot make one call grow without bound (bytes are capped by the transport).
_MAX_STREAM_EVENTS = 250_000
_MAX_STREAM_PARTS = 250_000
_SDK_CLEANUP_TIMEOUT_S = 2.0
# Modules whose own TypeError/ValueError means "the remote sent data the SDK could not parse".
_SDK_PARSE_MODULES = ("a2a.", "jsonrpc.", "google.protobuf.", "pydantic")
_MAX_CAUSE_DEPTH = 8

_STATE_MAP: dict[int, RemoteState] = {
    TaskState.TASK_STATE_COMPLETED: RemoteState.COMPLETED,
    TaskState.TASK_STATE_INPUT_REQUIRED: RemoteState.INPUT_REQUIRED,
    TaskState.TASK_STATE_AUTH_REQUIRED: RemoteState.AUTH_REQUIRED,
    TaskState.TASK_STATE_FAILED: RemoteState.FAILED,
    TaskState.TASK_STATE_REJECTED: RemoteState.REJECTED,
    TaskState.TASK_STATE_CANCELED: RemoteState.CANCELED,
}


# =========================================================== pure: card -> info


def _card_to_info(card: AgentCard) -> AgentCardInfo:
    schemes = tuple(
        _scheme_info(name, scheme) for name, scheme in card.security_schemes.items()
    )
    return AgentCardInfo(
        name=card.name,
        description=card.description,
        version=card.version,
        provider_organization=card.provider.organization,
        provider_url=card.provider.url,
        documentation_url=card.documentation_url,
        interfaces=tuple(
            CardInterface(
                url=i.url,
                protocol_binding=i.protocol_binding,
                protocol_version=i.protocol_version,
                tenant=i.tenant,
            )
            for i in card.supported_interfaces
        ),
        streaming=card.capabilities.streaming,
        push_notifications=card.capabilities.push_notifications,
        extended_card=card.capabilities.extended_agent_card,
        default_input_modes=tuple(card.default_input_modes),
        default_output_modes=tuple(card.default_output_modes),
        skills=tuple(
            CardSkill(
                id=s.id,
                name=s.name,
                description=s.description,
                tags=tuple(s.tags),
                examples=tuple(s.examples),
                input_modes=tuple(s.input_modes),
                output_modes=tuple(s.output_modes),
            )
            for s in card.skills
        ),
        security_schemes=schemes,
        security_requirements=tuple(
            tuple(req.schemes.keys()) for req in card.security_requirements
        ),
    )


def _scheme_info(name: str, scheme: Any) -> CardSecurityScheme:
    kind = scheme.WhichOneof("scheme")
    if kind == "api_key_security_scheme":
        s = scheme.api_key_security_scheme
        return CardSecurityScheme(
            name=name, kind="api_key", location=s.location.lower(), param_name=s.name
        )
    if kind == "http_auth_security_scheme":
        return CardSecurityScheme(
            name=name,
            kind="http",
            http_scheme=scheme.http_auth_security_scheme.scheme.lower(),
        )
    if kind == "oauth2_security_scheme":
        return CardSecurityScheme(name=name, kind="oauth2")
    if kind == "open_id_connect_security_scheme":
        return CardSecurityScheme(name=name, kind="openid_connect")
    if kind == "mtls_security_scheme":
        return CardSecurityScheme(name=name, kind="mtls")
    return CardSecurityScheme(name=name, kind="unknown")


def _card_result(card: AgentCard) -> tuple[AgentCardInfo, dict]:
    return _card_to_info(card), MessageToDict(card)


def parse_card(data: dict) -> tuple[AgentCardInfo, dict]:
    """Parse remote card JSON (v1.0 or legacy v0.3) into ``(normalized info, canonical v1 JSON)``.

    Raises:
        A2AClientAppError: ``A2A_INVALID_CARD`` for anything unparseable (never carries SDK text).
    """
    try:
        card = parse_agent_card(copy.deepcopy(data))  # the SDK mutates its input
        if not card.name:
            raise ValueError("card has no name")
        return _card_result(card)
    except Exception as exc:  # noqa: BLE001 - boundary over remote-controlled data
        logger.warning("a2a client: card rejected exc=%s", type(exc).__name__)
        raise A2AClientAppError(A2AErrorCode.A2A_INVALID_CARD) from None


def _pinned_card(spec: A2AConnectionSpec) -> AgentCard:
    """The SDK card for ``spec``, holding only the pinned interface so the SDK cannot pick another URL (S-3)."""
    card = ParseDict(dict(spec.raw_card), AgentCard(), ignore_unknown_fields=True)
    del card.supported_interfaces[:]
    card.supported_interfaces.append(
        AgentInterface(
            url=spec.rpc_url,
            protocol_binding=spec.rpc_binding,
            protocol_version=spec.rpc_protocol_version,
            tenant=spec.rpc_tenant,
        )
    )
    return card


# ======================================================== pure: parts / request


def _build_request(msg: OutgoingMessage) -> SendMessageRequest:
    parts = [Part(text=msg.text)]
    parts.extend(
        Part(raw=f.data, filename=f.name, media_type=f.media_type) for f in msg.files
    )
    message = Message(
        role=Role.ROLE_USER,
        message_id=str(uuid.uuid4()),
        context_id=msg.context_id or "",
        task_id=msg.task_id or "",
        parts=parts,
    )
    message.metadata.update({A2A_HOP_METADATA_KEY: msg.hop})
    # history_length=0: the remote must not echo our inline file bytes back (S-6).
    return SendMessageRequest(
        message=message, configuration=SendMessageConfiguration(history_length=0)
    )


@dataclasses.dataclass
class _Content:
    """Our own (protobuf-free) rendering of a list of parts."""

    texts: list[str] = dataclasses.field(default_factory=list)
    data: list[Any] = dataclasses.field(default_factory=list)
    files: list[RemoteFilePart] = dataclasses.field(default_factory=list)
    dropped: int = 0  # parts that could not be converted (e.g. NaN in a data part)

    def extend(self, other: _Content) -> None:
        self.texts.extend(other.texts)
        self.data.extend(other.data)
        self.files.extend(other.files)
        self.dropped += other.dropped


def _convert_parts(parts: Iterable[Part]) -> _Content:
    """Pure: text -> ``texts``, data -> JSON values, raw/url -> :class:`RemoteFilePart` (``data:`` URLs pass through)."""
    content = _Content()
    for part in parts:
        kind = part.WhichOneof("content")
        if kind == "text":
            content.texts.append(part.text)
        elif kind == "data":
            try:
                content.data.append(MessageToDict(part.data))
            except ValueError:  # NaN / Infinity cannot be represented as JSON
                content.dropped += 1
        elif kind == "raw":
            content.files.append(
                RemoteFilePart(
                    name=part.filename or None,
                    media_type=part.media_type or None,
                    raw=bytes(part.raw),
                )
            )
        elif kind == "url":
            content.files.append(
                RemoteFilePart(
                    name=part.filename or None,
                    media_type=part.media_type or None,
                    url=part.url,
                )
            )
    return content


# ======================================================= the per-call accumulator


@dataclasses.dataclass
class _Artifact:
    content: _Content
    complete: bool


class _Accumulator:
    """Folds one call's stream events into our own values (S-6).

    Mutable on purpose: a persistent fold copied every artifact per event (quadratic). Parts are
    converted on arrival, so no protobuf event stays referenced. ``apply`` is deterministic and
    touches only ``self``, so it is unit-testable without I/O.
    """

    def __init__(self) -> None:
        self.task_id = ""
        self.context_id = ""
        self.task_state: int = TaskState.TASK_STATE_UNSPECIFIED
        self.status_text = ""
        self.status_content = _Content()  # the latest status message's parts (files, e.g. on input-required)
        self.reply: _Content | None = None  # set by a direct Message reply
        self.artifacts: dict[str, _Artifact] = {}
        self.events = 0
        self.parts = 0

    def apply(self, event: StreamResponse) -> None:
        """Fold one event.

        Raises:
            RemoteCallError: ``A2A_RESPONSE_TOO_LARGE`` past the per-call event / part limits.
        """
        self.events += 1
        if self.events > _MAX_STREAM_EVENTS:
            raise RemoteCallError(A2AErrorCode.A2A_RESPONSE_TOO_LARGE, "StreamLimit")
        if event.HasField("task"):
            task = event.task
            self._ids(task.id, task.context_id)
            self._status(task.status)
            self.artifacts = {
                a.artifact_id: _Artifact(self._convert(a.parts), True)
                for a in task.artifacts
            }
        elif event.HasField("message"):
            message = event.message
            self._ids(message.task_id, message.context_id)
            self.reply = self._convert(message.parts)
        elif event.HasField("status_update"):
            update = event.status_update
            self._ids(update.task_id, update.context_id)
            self._status(update.status)
        elif event.HasField("artifact_update"):
            update = event.artifact_update
            self._ids(update.task_id, update.context_id)
            self._artifact(
                update.artifact.artifact_id,
                self._convert(update.artifact.parts),
                update.append,
                update.last_chunk,
            )

    def _ids(self, task_id: str, context_id: str) -> None:
        self.task_id = task_id or self.task_id
        self.context_id = context_id or self.context_id

    def _status(self, status: Any) -> None:
        self.task_state = status.state
        converted = self._convert(status.message.parts)
        self.status_text = "\n".join(converted.texts)
        self.status_content = _Content(files=list(converted.files), dropped=converted.dropped)

    def _convert(self, parts: Any) -> _Content:
        self.parts += len(parts)
        if self.parts > _MAX_STREAM_PARTS:
            raise RemoteCallError(A2AErrorCode.A2A_RESPONSE_TOO_LARGE, "StreamLimit")
        return _convert_parts(parts)

    def _artifact(
        self, key: str, content: _Content, append: bool, last_chunk: bool
    ) -> None:
        existing = self.artifacts.get(key)
        complete = last_chunk or not append
        if append and existing is not None:
            existing.content.extend(content)
            existing.complete = complete
        else:
            self.artifacts[key] = _Artifact(content, complete)

    @property
    def final_state(self) -> RemoteState | None:
        """The terminal / interrupted state reached so far (a direct reply counts), else None."""
        if self.reply is not None:
            return RemoteState.MESSAGE
        return _STATE_MAP.get(self.task_state)

    def to_outcome(
        self, error: A2AErrorCode | None, *, cancel_attempted: bool = False
    ) -> RemoteOutcome:
        """The call's outcome. ``error`` is what cut the stream (None: it ended cleanly).

        A reached final state wins over any error; a clean end without one is a protocol error.
        With an error only fully received artifacts are kept.
        """
        final = self.final_state
        if final is not None:
            error = None
        elif error is None:
            error = A2AErrorCode.A2A_PROTOCOL_ERROR
        if final is not None:
            state = final
        else:
            state = (
                RemoteState.TIMEOUT
                if error == A2AErrorCode.A2A_TIMEOUT
                else RemoteState.ERROR
            )
        content = self._content(complete_only=error is not None)
        return RemoteOutcome(
            state=state,
            task_id=self.task_id,
            context_id=self.context_id,
            texts=tuple(content.texts),
            data=tuple(content.data),
            files=tuple(content.files),
            status_text=self.status_text,
            error_code=error,
            cancel_attempted=cancel_attempted,
            complete_artifacts_only=error is not None and bool(self.artifacts),
        )

    def _content(self, *, complete_only: bool) -> _Content:
        if self.reply is not None and not complete_only:
            return self.reply
        content = _Content()
        for artifact in self.artifacts.values():
            if artifact.complete or not complete_only:
                content.extend(artifact.content)
        # Files carried by the latest status message (same conversion and caps) follow the artifacts' content.
        content.files.extend(self.status_content.files)
        return content

    @property
    def dropped_parts(self) -> int:
        contents = [a.content for a in self.artifacts.values()] + (
            [self.reply] if self.reply else []
        )
        return sum(c.dropped for c in contents) + self.status_content.dropped


# ====================================================== pure: exception mapping


def _cause_chain(exc: BaseException) -> Iterator[BaseException]:
    seen: set[int] = set()
    current: BaseException | None = exc
    while (
        current is not None and id(current) not in seen and len(seen) < _MAX_CAUSE_DEPTH
    ):
        seen.add(id(current))
        yield current
        current = current.__cause__


def _origin(exc: BaseException) -> str:
    """``module:line`` of the innermost traceback frame (never the exception text)."""
    tb = exc.__traceback__
    if tb is None:
        return "?"
    while tb.tb_next is not None:
        tb = tb.tb_next
    return f"{tb.tb_frame.f_globals.get('__name__', '?')}:{tb.tb_lineno}"


def _is_sdk_parse_error(exc: BaseException) -> bool:
    """A TypeError/ValueError raised by SDK / JSON-RPC / protobuf code while parsing the remote's data."""
    if not isinstance(exc, (TypeError, ValueError)):
        return False
    return _origin(exc).startswith(_SDK_PARSE_MODULES)


def _code_for(err: BaseException) -> A2AErrorCode | None:
    """Specific code for one exception in the chain (checked outermost first), else None."""
    if isinstance(err, FetchUnresolvableError):
        return A2AErrorCode.A2A_UNREACHABLE  # DNS failure, not a policy block
    if isinstance(err, SsrfBlockedError):
        return A2AErrorCode.A2A_BLOCKED_DESTINATION
    if isinstance(err, ResponseTooLargeError):
        return A2AErrorCode.A2A_RESPONSE_TOO_LARGE
    if isinstance(err, UnsupportedContentEncodingError):
        return A2AErrorCode.A2A_PROTOCOL_ERROR
    if isinstance(err, httpx.HTTPStatusError):
        auth = err.response.status_code in (401, 403)
        return A2AErrorCode.A2A_AUTH_FAILED if auth else A2AErrorCode.A2A_UNREACHABLE
    if isinstance(err, (A2AClientTimeoutError, TimeoutError, httpx.TimeoutException)):
        return A2AErrorCode.A2A_TIMEOUT
    if isinstance(err, (TaskNotFoundError, InvalidParamsError)):
        return A2AErrorCode.A2A_CONTEXT_REJECTED
    if isinstance(err, httpx.RequestError):
        return A2AErrorCode.A2A_UNREACHABLE
    return None


_KNOWN_FAMILIES = (
    A2AError,
    httpx.HTTPError,
    httpx.InvalidURL,
    FetchError,
    json.JSONDecodeError,
    ParseError,
    ValidationError,
    UnicodeError,
    RecursionError,
)


def _map_exception(exc: BaseException) -> A2AErrorCode | None:
    """Stable code for an SDK / httpx / SSRF failure, by type and ``__cause__`` chain (S-9, AD-8).

    Returns None for anything that is not a known remote-failure family: that is a programming
    error (or SDK drift) and the caller must not hide it. The exception text is never read.
    """
    chain = list(_cause_chain(exc))
    for err in chain:
        code = _code_for(err)
        if code is not None:
            return code
    if any(isinstance(e, _KNOWN_FAMILIES) or _is_sdk_parse_error(e) for e in chain):
        return A2AErrorCode.A2A_PROTOCOL_ERROR
    return None


# ============================================================= SDK I/O boundary


class StaticCredentialInterceptor(ClientCallInterceptor):
    """Adds the connection's header credentials to every call, whatever the card declares (S-5).

    A query-string API key is not handled here: it rides on the per-call httpx client's ``params``.
    """

    def __init__(self, auth: ConnectionAuth):
        self._headers = auth_headers(auth)

    async def before(self, args: BeforeArgs) -> None:
        if not self._headers:
            return
        if args.context is None:
            args.context = ClientCallContext()
        args.context.service_parameters = {
            **(args.context.service_parameters or {}),
            **self._headers,
        }

    async def after(self, args: AfterArgs) -> None:
        return None


def _log_failure(op: str, code: A2AErrorCode, exc_type: str) -> None:
    logger.warning("a2a client %s failed code=%s exc=%s", op, code, exc_type or "-")


@contextmanager
def _sdk_boundary() -> Iterator[None]:
    """Turn known remote-failure exceptions into :class:`RemoteCallError`; let anything else propagate.

    Anything that is not a known family is a programming error or SDK drift: log its class and
    ``module:line`` at ERROR (never the text) and re-raise it (AD-8).
    """
    try:
        yield
    except Exception as exc:
        code = _map_exception(exc)
        if code is None:
            logger.error(
                "a2a client unexpected error exc=%s at=%s",
                type(exc).__name__,
                _origin(exc),
            )
            raise
        raise RemoteCallError(code, type(exc).__name__) from None


async def _guard(awaitable: Any) -> Any:
    """Await one SDK call inside the boundary."""
    with _sdk_boundary():
        return await awaitable


async def _guarded_stream(
    stream: AsyncIterator[StreamResponse],
) -> AsyncIterator[StreamResponse]:
    """Yield SDK events; failures surface as :class:`RemoteCallError`. The consumer's code stays outside the boundary."""
    try:
        while True:
            with _sdk_boundary():
                try:
                    event = await anext(stream)
                except StopAsyncIteration:
                    return
            yield event
    finally:
        aclose = getattr(stream, "aclose", None)
        if aclose is not None:
            with suppress(Exception):
                await aclose()


async def _close_step(step: Any) -> asyncio.CancelledError | None:
    """Run one close step, bounded in time; return (do not raise) a native cancellation that hit it."""
    try:
        with anyio.move_on_after(_SDK_CLEANUP_TIMEOUT_S), suppress(Exception):
            await step()
    except asyncio.CancelledError as exc:
        return exc
    return None


async def _close_quietly(client: Any, http: httpx.AsyncClient) -> None:
    """Close the SDK client, then the httpx client, shielded from anyio cancellation and bounded in time.

    A native ``task.cancel()`` can still interrupt a step: it is remembered, the remaining step
    always runs (so the pool is not leaked), and the cancellation is re-raised at the end.
    """
    cancelled: asyncio.CancelledError | None = None
    with anyio.CancelScope(shield=True):
        if client is not None:
            cancelled = await _close_step(client.close)
        cancelled = await _close_step(http.aclose) or cancelled
    if cancelled is not None:
        raise cancelled


class A2ASdkAdapter:
    """Calls remote A2A agents through the SDK over per-call pinned HTTP clients (AD-3, AD-8)."""

    def __init__(self, http_factory: HttpClientFactory, cfg: A2AClientConfig):
        self._http = http_factory
        self._cfg = cfg

    @staticmethod
    def parse_card(data: dict) -> tuple[AgentCardInfo, dict]:
        """See module-level :func:`parse_card` (lets collaborators depend on the adapter, not the module)."""
        return parse_card(data)

    @staticmethod
    def with_interfaces_of(ext_raw: dict, public_raw: dict) -> dict:
        """``ext_raw`` with the interface list of ``public_raw`` (the card wire format is the adapter's)."""
        merged = dict(ext_raw)
        if "supportedInterfaces" in public_raw:
            merged["supportedInterfaces"] = public_raw["supportedInterfaces"]
        return merged

    @asynccontextmanager
    async def _open_client(
        self, spec: A2AConnectionSpec, *, timeout_s: float
    ) -> AsyncIterator[Any]:
        """Per-call SDK client; the underlying httpx client is always closed (S-2).

        Fails closed (``A2A_AUTH_FAILED``) when the header credentials cannot be sent safely, rather
        than calling the remote unauthenticated.
        """
        if auth_config_is_invalid(spec.auth):
            logger.warning(
                "a2a client auth config rejected scheme=%s", spec.auth.scheme
            )
            raise RemoteCallError(A2AErrorCode.A2A_AUTH_FAILED, "InvalidAuthConfig")
        http = self._http.create(spec, timeout_s=timeout_s)
        client = None
        try:
            with _sdk_boundary():
                factory = ClientFactory(
                    ClientConfig(
                        httpx_client=http,
                        streaming=True,
                        supported_protocol_bindings=list(SUPPORTED_BINDINGS),
                    )
                )
                client = factory.create(
                    _pinned_card(spec), [StaticCredentialInterceptor(spec.auth)]
                )
            yield client
        finally:
            await _close_quietly(client, http)

    async def send(
        self, spec: A2AConnectionSpec, msg: OutgoingMessage, *, deadline_s: float
    ) -> RemoteOutcome:
        """One message to the remote agent. Never raises for remote/transport problems (AD-8).

        Worst-case duration is ``deadline_s`` (stream) + ``cfg.cancel_timeout_s`` (best-effort
        ``cancel_task``) + at most 2 x 2 s of shielded cleanup. A caller with an overall budget must
        pass ``deadline_s = remaining - cfg.cancel_timeout_s`` so the cancel still fits.

        The stream is abandoned as soon as a terminal or interrupted state (or a direct reply)
        arrives. A timeout, or a stream that ends on a non-terminal state, triggers the cancel when
        the remote task id is known.
        """
        request = _build_request(msg)
        acc = _Accumulator()
        error: A2AErrorCode | None = None
        exc_type = ""
        cancel_attempted = False
        try:
            async with self._open_client(spec, timeout_s=deadline_s) as client:
                error, exc_type = await self._consume(client, request, acc, deadline_s)
                if acc.final_state is None and (
                    acc.task_id or error in (None, A2AErrorCode.A2A_TIMEOUT)
                ):
                    cancel_attempted = await self._cancel(client, acc.task_id)
        except RemoteCallError as exc:  # the client could not be opened
            error, exc_type = exc.code, exc.exc_type
        outcome = acc.to_outcome(error, cancel_attempted=cancel_attempted)
        if outcome.error_code is not None:
            _log_failure("send", outcome.error_code, exc_type)
        if acc.dropped_parts:
            logger.warning(
                "a2a client dropped %d unconvertible part(s)", acc.dropped_parts
            )
        return outcome

    @staticmethod
    async def _consume(
        client: Any, request: SendMessageRequest, acc: _Accumulator, deadline_s: float
    ) -> tuple[A2AErrorCode | None, str]:
        """Feed the stream into ``acc`` until a final state, the end, a failure or the deadline."""
        try:
            async with asyncio.timeout(deadline_s):
                async with aclosing(
                    _guarded_stream(client.send_message(request))
                ) as events:
                    async for event in events:
                        acc.apply(event)
                        if acc.final_state is not None:
                            break
        except TimeoutError:
            return A2AErrorCode.A2A_TIMEOUT, "TimeoutError"
        except RemoteCallError as exc:
            return exc.code, exc.exc_type
        return None, ""

    async def _cancel(self, client: Any, task_id: str) -> bool:
        """Best-effort ``cancel_task``, bounded by ``cancel_timeout_s``; True when a cancel was attempted (S-8)."""
        if not task_id:
            logger.warning("a2a client cancel skipped: remote task id unknown")
            return False
        try:
            async with asyncio.timeout(self._cfg.cancel_timeout_s):
                await _guard(client.cancel_task(CancelTaskRequest(id=task_id)))
        except RemoteCallError as exc:
            _log_failure("cancel", exc.code, exc.exc_type)
        except TimeoutError:
            _log_failure("cancel", A2AErrorCode.A2A_TIMEOUT, "TimeoutError")
        return True

    async def probe(self, spec: A2AConnectionSpec) -> ProbeResult:
        """``GetTask`` on an unknown id: a reachable, authorized server answers task-not-found (S-11)."""
        task_id = f"mattin-probe-{uuid.uuid4()}"
        exc_type = ""
        try:
            async with self._open_client(
                spec, timeout_s=self._cfg.card_timeout_s
            ) as client:
                async with asyncio.timeout(self._cfg.card_timeout_s):
                    await _guard(client.get_task(GetTaskRequest(id=task_id)))
            code = A2AErrorCode.A2A_PROTOCOL_ERROR  # a server must not know this id
        except RemoteCallError as exc:
            code, exc_type = exc.code, exc.exc_type
        except TimeoutError:
            code, exc_type = A2AErrorCode.A2A_TIMEOUT, "TimeoutError"
        if (
            code == A2AErrorCode.A2A_CONTEXT_REJECTED
        ):  # task-not-found / invalid-params: reachable and authorized
            return ProbeResult(ok=True)
        _log_failure("probe", code, exc_type)
        return ProbeResult(ok=False, error_code=code)

    async def fetch_extended_card(
        self, spec: A2AConnectionSpec
    ) -> tuple[AgentCardInfo, dict]:
        """The authenticated extended card (S-12); the public card when the remote declares none.

        Raises:
            A2AClientAppError: with the mapped code on any failure.
        """
        exc_type = ""
        try:
            async with self._open_client(
                spec, timeout_s=self._cfg.card_timeout_s
            ) as client:
                async with asyncio.timeout(self._cfg.card_timeout_s):
                    card = await _guard(
                        client.get_extended_agent_card(GetExtendedAgentCardRequest())
                    )
            if not card.name:
                raise RemoteCallError(A2AErrorCode.A2A_INVALID_CARD, "EmptyCard")
            return _card_result(card)
        except RemoteCallError as exc:
            code, exc_type = exc.code, exc.exc_type
        except TimeoutError:
            code, exc_type = A2AErrorCode.A2A_TIMEOUT, "TimeoutError"
        _log_failure("extended_card", code, exc_type)
        raise A2AClientAppError(code)
