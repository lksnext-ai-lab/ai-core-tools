"""Hermetic environment for the provider conformance checks (no real DNS, no network)."""

import asyncio
import logging
import socket
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager

import httpx
import pytest
from connectors import registry as connectors_registry
from connectors.core import http as core_http
from connectors.core.registry import ProviderRegistry
from utils import ssrf_guard

_REAL_ASYNC_CLIENT = httpx.AsyncClient  # captured at import, before any patching

Handler = Callable[[httpx.Request], httpx.Response]
Answers = Sequence[str] | Mapping[str, Sequence[str]]


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.rendered: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        # format() includes exc_text / traceback, which is where leaked URLs usually hide.
        self.rendered.append(logging.Formatter().format(record))


class ConformanceEnv:
    """What a check may touch: the provider registry plus fake DNS / HTTP / log capture."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, registry: ProviderRegistry) -> None:
        self.monkeypatch = monkeypatch
        self.registry = registry
        self.resolutions: list[str] = []  # hosts the fake resolvers (resolve_to, async_dns_answers) were asked for
        self.dns_attempts: list[str] = []  # recorded as well as raised: fail-closed code swallows the raise
        self._block_real_dns()

    # ---- registry -------------------------------------------------------------------------------
    @property
    def registered_keys(self) -> frozenset[str]:
        return self.registry.keys()

    # ---- DNS ------------------------------------------------------------------------------------
    def _block_real_dns(self) -> None:
        def sync_lookup(*args: object, **kwargs: object) -> list[object]:
            self.dns_attempts.append("socket.getaddrinfo")
            raise AssertionError("real DNS lookup attempted (socket.getaddrinfo)")

        async def loop_lookup(loop: object, *args: object, **kwargs: object) -> list[object]:
            self.dns_attempts.append("loop.getaddrinfo")
            raise AssertionError("real DNS lookup attempted (loop.getaddrinfo)")

        self.monkeypatch.setattr(socket, "getaddrinfo", sync_lookup)
        self.monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", loop_lookup)
        self.monkeypatch.setattr(core_http, "resolve_host", lambda host: sync_lookup())

    def assert_no_dns_attempts(self) -> None:
        assert not self.dns_attempts, f"real DNS lookup attempted during the check ({sorted(set(self.dns_attempts))})"

    def resolve_to(self, answers: Answers) -> None:
        """Synchronous DNS (``ensure_public_host``): the same answers for every host, or a host -> answers map."""

        def lookup(host: str) -> list[str]:
            self.resolutions.append(host)
            if isinstance(answers, Mapping):
                if host not in answers:
                    raise socket.gaierror("nxdomain")
                return list(answers[host])
            return list(answers)

        self.monkeypatch.setattr(core_http, "resolve_host", lookup)

    def resolve_fails(self) -> None:
        self.resolve_to({})

    def async_dns_answers(self, *addresses: str) -> list[str]:
        """What the pinned transport's asynchronous resolver returns at send time; returns the hosts asked."""
        asked: list[str] = []

        async def resolve(host: str) -> list[str]:
            asked.append(host)
            self.resolutions.append(host)
            return list(addresses)

        self.monkeypatch.setattr(ssrf_guard, "resolve_host_async", resolve)
        return asked

    # ---- HTTP -----------------------------------------------------------------------------------
    def mock_http(self, handler: Handler) -> list[httpx.Request]:
        """Route every ``httpx.AsyncClient`` through ``MockTransport``; returns the list of seen requests."""
        seen: list[httpx.Request] = []

        def respond(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return handler(request)

        def factory(*args: object, **kwargs: object) -> httpx.AsyncClient:
            options = {k: v for k, v in kwargs.items() if k != "transport"}
            return _REAL_ASYNC_CLIENT(*args, transport=httpx.MockTransport(respond), **options)  # type: ignore[arg-type]

        self.monkeypatch.setattr(httpx, "AsyncClient", factory)
        return seen

    def real_http(self) -> None:
        """Undo ``mock_http``: the provider builds its genuine client (pinned SSRF transport)."""
        self.monkeypatch.setattr(httpx, "AsyncClient", _REAL_ASYNC_CLIENT)

    # ---- logs -----------------------------------------------------------------------------------
    @contextmanager
    def capture_logs(self) -> Iterator[list[str]]:
        """Collect every log record (any logger, DEBUG and up) as rendered text, including tracebacks.

        Records are taken in ``Logger.callHandlers`` (so loggers with ``propagate=False``, disabled loggers and ones
        created during the capture are all covered); every logger with its own level is forced to DEBUG, ``disabled``
        flags and ``logging.disable`` are lifted, and everything is restored afterwards.
        """
        handler = _Capture()
        root = logging.getLogger()
        manager = logging.root.manager
        loggers = [root] + [lg for lg in manager.loggerDict.values() if isinstance(lg, logging.Logger)]
        saved_levels = {lg: lg.level for lg in loggers if lg.level != logging.NOTSET or lg is root}
        saved_disabled = {lg: lg.disabled for lg in loggers if lg.disabled}
        saved_disable = manager.disable
        original = logging.Logger.callHandlers

        def call_handlers(logger: logging.Logger, record: logging.LogRecord) -> None:
            handler.handle(record)
            original(logger, record)

        logging.disable(logging.NOTSET)
        for lg in saved_disabled:
            lg.disabled = False
        for lg in saved_levels:
            lg.setLevel(logging.DEBUG)
        logging.Logger.callHandlers = call_handlers  # type: ignore[method-assign]
        try:
            yield handler.rendered
        finally:
            logging.Logger.callHandlers = original  # type: ignore[method-assign]
            for lg, level in saved_levels.items():
                lg.setLevel(level)
            for lg, flag in saved_disabled.items():
                lg.disabled = flag
            logging.disable(saved_disable)


def make_env(
    monkeypatch: pytest.MonkeyPatch, provider: object | None = None, *, register: bool = True,
) -> ConformanceEnv:
    """Environment over the shipped registry; with ``provider`` and ``register`` it is added through ``ProviderRegistry``
    (so descriptor/protocol validation applies) and ``connectors.registry`` is pointed at the new registry."""
    providers = {p.descriptor.key: p for p in connectors_registry.list_providers()}  # type: ignore[attr-defined]
    if provider is not None and register:
        providers[provider.descriptor.key] = provider  # type: ignore[attr-defined]
    registry = ProviderRegistry(providers)  # type: ignore[arg-type]
    monkeypatch.setattr(connectors_registry, "_REGISTRY", registry)
    return ConformanceEnv(monkeypatch, registry)
