"""Review-board round 1 hardening of step_005: caps, deadlines, cleanup, fail-closed paths.

Reuses the scripted-remote helpers of ``test_sdk_adapter``.
"""

from __future__ import annotations

import asyncio
import gzip
import json
import logging
import os
import time
from dataclasses import replace

import httpx
import pytest
from a2a.types import a2a_pb2 as pb
from google.protobuf.json_format import MessageToDict
from services.a2a_client import sdk_adapter
from services.a2a_client.errors import A2AClientAppError, A2AErrorCode
from services.a2a_client.http import (
    ByteCappedTransport,
    PinnedHttpClientFactory,
    ResponseTooLargeError,
    UnsupportedContentEncodingError,
    _CountingStream,
)
from services.a2a_client.sdk_adapter import A2ASdkAdapter
from services.a2a_client.types import (
    SUPPORTED_BINDINGS,
    AuthScheme,
    ConnectionAuth,
    RemoteState,
)

from .test_sdk_adapter import CFG, MSG, Remote, _rpc, _spec, _sse, _sse_response, _task

pytestmark = pytest.mark.asyncio


def _status(state, task_id="t1") -> pb.StreamResponse:
    return pb.StreamResponse(
        status_update=pb.TaskStatusUpdateEvent(
            task_id=task_id, context_id="c1", status=pb.TaskStatus(state=state)
        )
    )


def _cancel_ok(body) -> httpx.Response:
    return _rpc(body, MessageToDict(_task(pb.TASK_STATE_CANCELED)))


# ------------------------------------------------------------------ H1 / L11


async def test_gzip_bomb_under_the_cap_is_refused_before_decoding():
    bomb = gzip.compress(b"0" * 5_000_000)
    assert len(bomb) < 10_000

    async def responder(request, body):
        return httpx.Response(
            200, headers={"content-encoding": "gzip"}, stream=httpx.ByteStream(bomb)
        )

    out = (
        await Remote(responder)
        .adapter(max_response_bytes=100_000)
        .send(_spec(), MSG, deadline_s=5)
    )
    assert (
        out.state is RemoteState.ERROR
        and out.error_code is A2AErrorCode.A2A_PROTOCOL_ERROR
    )
    assert out.texts == () and out.data == () and out.files == ()


async def test_content_encoding_is_refused_and_identity_is_accepted():
    def handler(request):
        encoding = request.url.path.lstrip("/")
        return httpx.Response(
            200, headers={"content-encoding": encoding}, stream=httpx.ByteStream(b"ok")
        )

    async with httpx.AsyncClient(
        transport=ByteCappedTransport(httpx.MockTransport(handler), 1000)
    ) as client:
        for bad in ("gzip", "br", "deflate", "gzip, identity"):
            with pytest.raises(UnsupportedContentEncodingError):
                await client.get(f"https://a.example.test/{bad}")
        assert (await client.get("https://a.example.test/identity")).content == b"ok"


async def test_error_responses_are_truncated_to_a_small_cap():
    def handler(request):
        return httpx.Response(500, stream=httpx.ByteStream(b"e" * 100_000))

    transport = ByteCappedTransport(httpx.MockTransport(handler), 10_000_000)
    async with httpx.AsyncClient(transport=transport) as client:
        response = await client.get("https://a.example.test/")
    assert response.status_code == 500 and len(response.content) == 64 * 1024


async def test_401_with_a_large_body_is_still_an_auth_failure():
    async def responder(request, body):
        return httpx.Response(401, stream=httpx.ByteStream(b"e" * 200_000))

    out = await Remote(responder).adapter().send(_spec(), MSG, deadline_s=5)
    assert out.error_code is A2AErrorCode.A2A_AUTH_FAILED

    async def streaming(request, body):
        return httpx.Response(
            401,
            headers={"content-type": "text/event-stream"},
            stream=httpx.ByteStream(b"e" * 200_000),
        )

    out = (
        await Remote(streaming).adapter().send(_spec(streaming=True), MSG, deadline_s=5)
    )
    assert out.error_code is A2AErrorCode.A2A_AUTH_FAILED


async def test_counting_stream_raises_for_an_async_generator_body_without_content_length():
    async def body():
        for _ in range(10):
            yield b"z" * 100

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            async for chunk in body():
                yield chunk

    request = httpx.Request("GET", "https://a.example.test/")
    counted = []
    with pytest.raises(ResponseTooLargeError):
        async for chunk in _CountingStream(Stream(), 450, request):
            counted.append(chunk)
    assert len(counted) == 4


# ------------------------------------------------------------------------ H3


async def test_cancel_still_fits_in_deadline_plus_cancel_timeout():
    async def stream():
        yield _sse(pb.StreamResponse(task=_task(pb.TASK_STATE_WORKING)))
        await asyncio.sleep(30)

    async def responder(request, body):
        if body["method"] == "CancelTask":
            await asyncio.sleep(0.3)
            return _cancel_ok(body)
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=stream()
        )

    remote = Remote(responder)
    adapter = remote.adapter(cancel_timeout_s=0.8)
    async with asyncio.timeout(0.3 + 0.8 + 1.0):
        out = await adapter.send(_spec(streaming=True), MSG, deadline_s=0.3)
    assert out.state is RemoteState.TIMEOUT and out.cancel_attempted
    assert [m for m, _ in remote.calls] == ["SendStreamingMessage", "CancelTask"]


async def test_hanging_cancel_is_bounded_by_cancel_timeout():
    async def stream():
        yield _sse(pb.StreamResponse(task=_task(pb.TASK_STATE_WORKING)))
        await asyncio.sleep(30)

    async def responder(request, body):
        if body["method"] == "CancelTask":
            await asyncio.sleep(30)
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=stream()
        )

    started = time.perf_counter()
    out = (
        await Remote(responder)
        .adapter(cancel_timeout_s=0.3)
        .send(_spec(streaming=True), MSG, deadline_s=0.3)
    )
    assert out.cancel_attempted and out.error_code is A2AErrorCode.A2A_TIMEOUT
    assert time.perf_counter() - started < 0.3 + 0.3 + 1.5


# ------------------------------------------------------------------- M1 / L1


async def test_programming_error_in_the_sdk_region_propagates_and_is_logged(
    monkeypatch, caplog
):
    async def boom(self, args):
        raise AttributeError("secret-attr-text")

    monkeypatch.setattr(sdk_adapter.StaticCredentialInterceptor, "before", boom)

    async def responder(request, body):
        return httpx.Response(200)

    adapter = Remote(responder).adapter()
    auth = ConnectionAuth(scheme=AuthScheme.BEARER, token="t")
    with caplog.at_level(logging.ERROR), pytest.raises(AttributeError):
        await adapter.send(_spec(auth), MSG, deadline_s=5)
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert (
        errors
        and "AttributeError" in errors[0].getMessage()
        and "secret-attr-text" not in errors[0].getMessage()
    )


async def test_nan_in_a_remote_data_part_does_not_break_send():
    task = MessageToDict(_task())
    task["artifacts"] = [
        {"artifactId": "a", "parts": [{"data": {"x": float("nan")}}, {"text": "kept"}]}
    ]

    async def responder(request, body):
        return httpx.Response(
            200,
            content=json.dumps(
                {"jsonrpc": "2.0", "id": body["id"], "result": {"task": task}}
            ),
        )

    out = await Remote(responder).adapter().send(_spec(), MSG, deadline_s=5)
    assert (
        out.state is RemoteState.COMPLETED and out.texts == ("kept",) and out.data == ()
    )


async def test_corrupt_stored_card_is_a_protocol_error_not_an_exception():
    spec = replace(_spec(), raw_card={"supportedInterfaces": "not-a-list"})

    async def responder(request, body):
        raise AssertionError("must not be called")

    out = await Remote(responder).adapter().send(spec, MSG, deadline_s=5)
    assert (
        out.state is RemoteState.ERROR
        and out.error_code is A2AErrorCode.A2A_PROTOCOL_ERROR
    )


# ------------------------------------------------------------------- M2 / M3


async def test_stream_ending_non_terminal_cancels_the_task():
    async def responder(request, body):
        if body["method"] == "CancelTask":
            return _cancel_ok(body)
        done = pb.StreamResponse(
            artifact_update=pb.TaskArtifactUpdateEvent(
                task_id="t1",
                artifact=pb.Artifact(artifact_id="a", parts=[pb.Part(text="partial")]),
                append=True,
            )
        )
        return _sse_response(pb.StreamResponse(task=_task(pb.TASK_STATE_WORKING)), done)

    remote = Remote(responder)
    out = await remote.adapter().send(_spec(streaming=True), MSG, deadline_s=5)
    assert out.error_code is A2AErrorCode.A2A_PROTOCOL_ERROR and out.cancel_attempted
    assert out.texts == () and out.complete_artifacts_only is True
    assert "CancelTask" in [m for m, _ in remote.calls]


async def test_final_state_ends_the_call_even_if_the_stream_stays_open():
    async def stream():
        yield _sse(
            pb.StreamResponse(task=_task(pb.TASK_STATE_WORKING)),
            _status(pb.TASK_STATE_COMPLETED),
        )
        await asyncio.sleep(30)

    async def responder(request, body):
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=stream()
        )

    remote = Remote(responder)
    started = time.perf_counter()
    out = await remote.adapter().send(_spec(streaming=True), MSG, deadline_s=10)
    assert (
        out.state is RemoteState.COMPLETED
        and out.error_code is None
        and not out.cancel_attempted
    )
    assert time.perf_counter() - started < 3
    assert [m for m, _ in remote.calls] == ["SendStreamingMessage"]


# ------------------------------------------------------------------------ M5


async def test_caller_cancellation_still_closes_the_http_client():
    created: list[httpx.AsyncClient] = []

    class Spy(PinnedHttpClientFactory):
        def create(self, spec, *, timeout_s):
            created.append(super().create(spec, timeout_s=timeout_s))
            return created[-1]

    started = asyncio.Event()

    async def responder(request, body):
        started.set()
        await asyncio.sleep(30)

    remote = Remote(responder)
    adapter = A2ASdkAdapter(
        Spy(CFG, transport_factory=lambda: httpx.MockTransport(remote)), CFG
    )
    task = asyncio.create_task(adapter.send(_spec(), MSG, deadline_s=30))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert created[0].is_closed


# ----------------------------------------------------------------- L10 / misc


async def test_probe_timeout_maps_to_timeout():
    async def responder(request, body):
        await asyncio.sleep(30)

    result = await Remote(responder).adapter(card_timeout_s=0.2).probe(_spec())
    assert not result.ok and result.error_code is A2AErrorCode.A2A_TIMEOUT


async def test_fetch_extended_card_timeout_raises_timeout():
    async def responder(request, body):
        await asyncio.sleep(30)

    with pytest.raises(A2AClientAppError) as exc:
        await (
            Remote(responder)
            .adapter(card_timeout_s=0.2)
            .fetch_extended_card(_spec(extended=True))
        )
    assert exc.value.error_code == "A2A_TIMEOUT"


async def test_factory_builds_the_expected_client():
    cfg = replace(CFG, connect_timeout_s=3.0)
    client = PinnedHttpClientFactory(
        cfg,
        transport_factory=lambda: httpx.MockTransport(lambda r: httpx.Response(200)),
    ).create(_spec(), timeout_s=42.0)
    try:
        assert client.timeout.connect == 3.0 and client.timeout.read == 42.0
        assert (
            client.follow_redirects is False
            and client.headers["accept-encoding"] == "identity"
        )
    finally:
        await client.aclose()


def test_constants_and_environment():
    assert SUPPORTED_BINDINGS == ("JSONRPC",)
    assert isinstance(ConnectionAuth().scheme, AuthScheme)
    assert "OTEL_INSTRUMENTATION_A2A_SDK_ENABLED" in os.environ


# ---------------------------------------------------------------- round 2

GARBAGE = [
    pytest.param(b"\xff\xfe{", id="bad-utf8-brace"),
    pytest.param(b"[" * 200_000, id="deep-brackets"),
    pytest.param(b"\xff\xfe\x00" * 50, id="utf16-noise"),
]


@pytest.mark.parametrize("garbage", GARBAGE)
async def test_garbage_bodies_never_raise_non_streaming(garbage):
    async def responder(request, body):
        return httpx.Response(200, content=garbage)

    adapter = Remote(responder).adapter()
    out = await adapter.send(_spec(), MSG, deadline_s=5)
    assert (
        out.state is RemoteState.ERROR
        and out.error_code is A2AErrorCode.A2A_PROTOCOL_ERROR
    )
    assert (await adapter.probe(_spec())).error_code is A2AErrorCode.A2A_PROTOCOL_ERROR
    with pytest.raises(A2AClientAppError) as exc:
        await adapter.fetch_extended_card(_spec(extended=True))
    assert exc.value.error_code == "A2A_PROTOCOL_ERROR"


@pytest.mark.parametrize("garbage", GARBAGE)
async def test_garbage_bodies_never_raise_streaming(garbage):
    async def responder(request, body):
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=b"data: " + garbage + b"\n\n",
        )

    out = (
        await Remote(responder).adapter().send(_spec(streaming=True), MSG, deadline_s=5)
    )
    assert (
        out.state is RemoteState.ERROR
        and out.error_code is A2AErrorCode.A2A_PROTOCOL_ERROR
    )


async def test_close_runs_the_httpx_close_even_after_repeated_native_cancellation():
    http = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200))
    )

    class SlowClient:
        async def close(self):
            await asyncio.sleep(30)

    task = asyncio.create_task(sdk_adapter._close_quietly(SlowClient(), http))
    await asyncio.sleep(0.05)
    task.cancel()
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert http.is_closed


async def test_response_too_large_mid_stream_still_cancels_the_known_task():
    async def stream():
        yield _sse(pb.StreamResponse(task=_task(pb.TASK_STATE_WORKING)))
        yield b"data: " + b"y" * 5000

    async def responder(request, body):
        if body["method"] == "CancelTask":
            return _cancel_ok(body)
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=stream()
        )

    remote = Remote(responder)
    out = await remote.adapter(max_response_bytes=1500).send(
        _spec(streaming=True), MSG, deadline_s=5
    )
    assert (
        out.error_code is A2AErrorCode.A2A_RESPONSE_TOO_LARGE and out.cancel_attempted
    )
    assert "CancelTask" in [m for m, _ in remote.calls]


def test_status_message_parts_count_toward_the_part_limit(monkeypatch):
    monkeypatch.setattr(sdk_adapter, "_MAX_STREAM_PARTS", 1)
    status = pb.TaskStatus(
        state=pb.TASK_STATE_WORKING,
        message=pb.Message(parts=[pb.Part(text="a"), pb.Part(text="b")]),
    )
    with pytest.raises(sdk_adapter.RemoteCallError):
        sdk_adapter._Accumulator().apply(
            pb.StreamResponse(
                status_update=pb.TaskStatusUpdateEvent(task_id="t", status=status)
            )
        )
