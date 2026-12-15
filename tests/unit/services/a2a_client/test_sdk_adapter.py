"""Unit coverage for ``services.a2a_client`` step_005: http factory + SDK adapter.

No network: a scripted remote is an ``httpx.MockTransport`` injected through the real
``PinnedHttpClientFactory`` (so the byte cap, ``params=`` and client flags are exercised).
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import time
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from a2a.client.errors import A2AClientError, A2AClientTimeoutError
from a2a.types import a2a_pb2 as pb
from a2a.utils.errors import InvalidParamsError, TaskNotFoundError
from google.protobuf.json_format import MessageToDict
from services.a2a_client import sdk_adapter
from services.a2a_client.errors import (
    HTTP_STATUS,
    MESSAGES,
    A2AClientAppError,
    A2AErrorCode,
    RemoteCallError,
)
from services.a2a_client.http import (
    ByteCappedTransport,
    PinnedHttpClientFactory,
    ResponseTooLargeError,
    UnsupportedContentEncodingError,
    auth_headers,
    auth_query,
)
from services.a2a_client.sdk_adapter import (
    A2ASdkAdapter,
    _Accumulator,
    _map_exception,
    parse_card,
)
from services.a2a_client.types import (
    A2AConnectionSpec,
    AgentCardInfo,
    ConnectionAuth,
    OutgoingFile,
    OutgoingMessage,
    RemoteState,
)
from utils.a2a_client_config import get_a2a_client_config
from utils.a2a_hops import A2A_HOP_METADATA_KEY, read_hop
from utils.ssrf_guard import FetchUnresolvableError, SsrfBlockedError

RPC_URL = "https://remote.example.test/rpc"
QUERY_KEY = "sekret-query-key-123"
USER_TEXT = "USER-MESSAGE-TEXT-xyz"

CFG = get_a2a_client_config()


def _card_json(
    *,
    streaming: bool = False,
    extra_interfaces: tuple[str, ...] = (),
    extended: bool = False,
) -> dict:
    interfaces = [
        {"url": u, "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}
        for u in extra_interfaces
    ]
    interfaces.append(
        {"url": RPC_URL, "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}
    )
    return {
        "name": "Remote",
        "description": "d",
        "version": "1",
        "supportedInterfaces": interfaces,
        "capabilities": {"streaming": streaming, "extendedAgentCard": extended},
        "defaultInputModes": ["text/plain"],
        "defaultOutputModes": ["text/plain"],
        "skills": [{"id": "s1", "name": "S", "description": "d", "tags": ["t"]}],
    }


def _spec(auth: ConnectionAuth | None = None, **card_kwargs) -> A2AConnectionSpec:
    info, raw = parse_card(_card_json(**card_kwargs))
    return A2AConnectionSpec(
        connection_id=1,
        app_id=1,
        name="remote",
        tool_name="remote",
        card_info=info,
        raw_card=raw,
        rpc_url=RPC_URL,
        rpc_binding="JSONRPC",
        rpc_protocol_version="1.0",
        auth=auth or ConnectionAuth(),
        verified=True,
    )


class Remote:
    """A scripted remote: records requests and answers by JSON-RPC method."""

    def __init__(self, responder):
        self.responder = responder
        self.requests: list[httpx.Request] = []
        self.calls: list[tuple[str, dict]] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        body = json.loads(request.content) if request.content else {}
        self.calls.append((body.get("method", ""), body.get("params", {})))
        return await self.responder(request, body)

    def adapter(self, **cfg_overrides) -> A2ASdkAdapter:
        cfg = replace(CFG, **cfg_overrides)
        return A2ASdkAdapter(
            PinnedHttpClientFactory(
                cfg, transport_factory=lambda: httpx.MockTransport(self)
            ),
            cfg,
        )


def _rpc(body: dict, result: dict) -> httpx.Response:
    return httpx.Response(
        200, json={"jsonrpc": "2.0", "id": body["id"], "result": result}
    )


def _rpc_error(body: dict, code: int, message: str = "nope") -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "jsonrpc": "2.0",
            "id": body["id"],
            "error": {"code": code, "message": message},
        },
    )


def _task(
    state=pb.TASK_STATE_COMPLETED, *, parts=None, task_id="t1", status_text=""
) -> pb.Task:
    task = pb.Task(id=task_id, context_id="c1", status=pb.TaskStatus(state=state))
    if status_text:
        task.status.message.parts.append(pb.Part(text=status_text))
    if parts is not None:
        task.artifacts.append(pb.Artifact(artifact_id="a1", parts=parts))
    return task


def _sse(*events: pb.StreamResponse, body_id: str = "x") -> bytes:
    out = b""
    for ev in events:
        payload = {"jsonrpc": "2.0", "id": body_id, "result": MessageToDict(ev)}
        out += b"data: " + json.dumps(payload).encode() + b"\n\n"
    return out


def _sse_response(*events: pb.StreamResponse) -> httpx.Response:
    return httpx.Response(
        200, headers={"content-type": "text/event-stream"}, content=_sse(*events)
    )


MSG = OutgoingMessage(text=USER_TEXT, hop=2)


# ----------------------------------------------------------------- happy paths


async def test_completed_task_with_text_data_raw_and_url_parts():
    data_part = pb.Part()
    data_part.data.struct_value.update({"k": "v"})
    parts = [
        pb.Part(text="hello"),
        data_part,
        pb.Part(
            raw=b"\x00\x01", filename="a.bin", media_type="application/octet-stream"
        ),
        pb.Part(
            url="data:text/plain;base64,aGk=", filename="b.txt", media_type="text/plain"
        ),
    ]

    async def responder(request, body):
        return _rpc(
            body,
            MessageToDict(
                pb.SendMessageResponse(task=_task(parts=parts, status_text="done"))
            ),
        )

    remote = Remote(responder)
    out = await remote.adapter().send(_spec(), MSG, deadline_s=5)

    assert out.state is RemoteState.COMPLETED
    assert (out.task_id, out.context_id) == ("t1", "c1")
    assert out.texts == ("hello",)
    assert out.data == ({"k": "v"},)
    assert out.status_text == "done"
    assert out.error_code is None and not out.cancel_attempted
    raw_file, url_file = out.files
    assert (raw_file.name, raw_file.media_type, raw_file.raw, raw_file.url) == (
        "a.bin",
        "application/octet-stream",
        b"\x00\x01",
        None,
    )
    assert (url_file.name, url_file.url, url_file.raw) == (
        "b.txt",
        "data:text/plain;base64,aGk=",
        None,
    )
    assert [m for m, _ in remote.calls] == ["SendMessage"]


async def test_direct_message_reply():
    async def responder(request, body):
        msg = pb.Message(
            message_id="m",
            context_id="c9",
            role=pb.ROLE_AGENT,
            parts=[pb.Part(text="pong")],
        )
        return _rpc(body, MessageToDict(pb.SendMessageResponse(message=msg)))

    out = await Remote(responder).adapter().send(_spec(), MSG, deadline_s=5)
    assert out.state is RemoteState.MESSAGE
    assert out.texts == ("pong",)
    assert out.context_id == "c9"


async def test_sse_stream_appended_artifact_chunks_and_input_required():
    def art(append, last, text):
        return pb.StreamResponse(
            artifact_update=pb.TaskArtifactUpdateEvent(
                task_id="t1",
                context_id="c1",
                artifact=pb.Artifact(artifact_id="a1", parts=[pb.Part(text=text)]),
                append=append,
                last_chunk=last,
            )
        )

    status = pb.StreamResponse(
        status_update=pb.TaskStatusUpdateEvent(
            task_id="t1",
            context_id="c1",
            status=pb.TaskStatus(
                state=pb.TASK_STATE_INPUT_REQUIRED,
                message=pb.Message(parts=[pb.Part(text="which city?")]),
            ),
        )
    )

    async def responder(request, body):
        assert body["method"] == "SendStreamingMessage"
        return _sse_response(
            pb.StreamResponse(task=_task(pb.TASK_STATE_SUBMITTED)),
            art(False, False, "one "),
            art(True, False, "two "),
            art(True, True, "three"),
            status,
        )

    out = (
        await Remote(responder).adapter().send(_spec(streaming=True), MSG, deadline_s=5)
    )
    assert out.state is RemoteState.INPUT_REQUIRED
    assert out.texts == ("one ", "two ", "three")
    assert out.status_text == "which city?"
    assert out.task_id == "t1"


async def test_mid_stream_drop_keeps_only_complete_artifacts():
    def art(aid, append, last, text):
        return pb.StreamResponse(
            artifact_update=pb.TaskArtifactUpdateEvent(
                task_id="t1",
                artifact=pb.Artifact(artifact_id=aid, parts=[pb.Part(text=text)]),
                append=append,
                last_chunk=last,
            )
        )

    async def stream():
        yield _sse(
            art("done", False, True, "complete"),
            art("open", False, False, "half"),
            art("open", True, False, "-more"),
        )
        raise httpx.ReadError("connection reset")

    async def responder(request, body):
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=stream()
        )

    out = (
        await Remote(responder).adapter().send(_spec(streaming=True), MSG, deadline_s=5)
    )
    assert out.state is RemoteState.ERROR
    assert out.error_code is A2AErrorCode.A2A_UNREACHABLE
    assert out.texts == ("complete",)
    assert out.complete_artifacts_only is True


# --------------------------------------------------------------------- errors


async def test_401_with_query_key_maps_to_auth_failed_and_leaks_nothing(caplog):
    auth = ConnectionAuth(
        scheme="api_key",
        api_key_location="query",
        api_key_name="key",
        api_key_value=QUERY_KEY,
    )

    async def responder(request, body):
        return httpx.Response(401, json={"error": "no"})

    remote = Remote(responder)
    with caplog.at_level(logging.DEBUG):
        out = await remote.adapter().send(_spec(auth), MSG, deadline_s=5)

    assert (
        out.state is RemoteState.ERROR
        and out.error_code is A2AErrorCode.A2A_AUTH_FAILED
    )
    assert QUERY_KEY in str(remote.requests[0].url)  # the remote did receive the key
    assert QUERY_KEY not in repr(out)
    assert any(
        "a2a client send failed" in r.getMessage() for r in caplog.records
    )  # not vacuous
    assert all(QUERY_KEY not in r.getMessage() for r in caplog.records)
    assert all(QUERY_KEY not in str(r.__dict__) for r in caplog.records)


async def test_logs_never_contain_message_text_or_key(caplog):
    auth = ConnectionAuth(scheme="bearer", token="tok-SECRET-999")

    async def responder(request, body):
        raise httpx.ConnectError(f"cannot reach {request.url} {USER_TEXT}")

    with caplog.at_level(logging.DEBUG):
        out = await Remote(responder).adapter().send(_spec(auth), MSG, deadline_s=5)
    assert out.error_code is A2AErrorCode.A2A_UNREACHABLE
    blob = " ".join(r.getMessage() for r in caplog.records)
    assert (
        USER_TEXT not in blob
        and "tok-SECRET-999" not in blob
        and "remote.example.test" not in blob
    )


async def test_connect_error_maps_to_unreachable():
    async def responder(request, body):
        raise httpx.ConnectError("boom")

    out = await Remote(responder).adapter().send(_spec(), MSG, deadline_s=5)
    assert (
        out.state is RemoteState.ERROR
        and out.error_code is A2AErrorCode.A2A_UNREACHABLE
    )


async def test_ssrf_block_maps_to_blocked_destination():
    async def responder(request, body):
        raise SsrfBlockedError("blocked")

    out = await Remote(responder).adapter().send(_spec(), MSG, deadline_s=5)
    assert out.error_code is A2AErrorCode.A2A_BLOCKED_DESTINATION


async def test_malformed_json_maps_to_protocol_error():
    async def responder(request, body):
        return httpx.Response(200, content=b"{not json")

    out = await Remote(responder).adapter().send(_spec(), MSG, deadline_s=5)
    assert out.error_code is A2AErrorCode.A2A_PROTOCOL_ERROR


async def test_task_not_found_maps_to_context_rejected():
    async def responder(request, body):
        return _rpc_error(body, -32001)

    out = await Remote(responder).adapter().send(_spec(), MSG, deadline_s=5)
    assert out.error_code is A2AErrorCode.A2A_CONTEXT_REJECTED


async def test_redirect_is_not_followed():
    async def responder(request, body):
        return httpx.Response(307, headers={"location": "https://evil.example.test/"})

    remote = Remote(responder)
    out = await remote.adapter().send(_spec(), MSG, deadline_s=5)
    assert out.error_code is A2AErrorCode.A2A_UNREACHABLE
    assert len(remote.requests) == 1


async def test_response_over_cap_maps_to_response_too_large():
    async def responder(request, body):
        return httpx.Response(200, content=b"x" * 5000)

    out = (
        await Remote(responder)
        .adapter(max_response_bytes=1000)
        .send(_spec(), MSG, deadline_s=5)
    )
    assert out.error_code is A2AErrorCode.A2A_RESPONSE_TOO_LARGE


async def test_streamed_response_over_cap_without_content_length():
    async def stream():
        for _ in range(10):
            yield b"data: " + b"y" * 400 + b"\n\n"

    async def responder(request, body):
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=stream()
        )

    out = (
        await Remote(responder)
        .adapter(max_response_bytes=300)
        .send(_spec(streaming=True), MSG, deadline_s=5)
    )
    assert out.error_code is A2AErrorCode.A2A_RESPONSE_TOO_LARGE


# -------------------------------------------------------------------- timeouts


async def test_timeout_with_known_task_id_cancels_the_remote_task():
    first = pb.StreamResponse(task=_task(pb.TASK_STATE_WORKING))

    async def stream():
        yield _sse(first)
        await asyncio.sleep(30)

    async def responder(request, body):
        if body["method"] == "CancelTask":
            return _rpc(body, MessageToDict(_task(pb.TASK_STATE_CANCELED)))
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=stream()
        )

    remote = Remote(responder)
    out = await remote.adapter().send(_spec(streaming=True), MSG, deadline_s=0.3)

    assert (
        out.state is RemoteState.TIMEOUT and out.error_code is A2AErrorCode.A2A_TIMEOUT
    )
    assert out.cancel_attempted is True and out.task_id == "t1"
    cancel = [params for method, params in remote.calls if method == "CancelTask"]
    assert cancel and cancel[0]["id"] == "t1"


async def test_timeout_without_task_id_skips_cancel():
    async def responder(request, body):
        await asyncio.sleep(30)

    remote = Remote(responder)
    out = await remote.adapter().send(_spec(), MSG, deadline_s=0.2)
    assert out.state is RemoteState.TIMEOUT
    assert out.cancel_attempted is False
    assert [m for m, _ in remote.calls] == ["SendMessage"]


# ----------------------------------------------------------- request contents


async def _capture(
    spec: A2AConnectionSpec, msg: OutgoingMessage = MSG, **adapter_kwargs
) -> Remote:
    async def responder(request, body):
        return _rpc(body, MessageToDict(pb.SendMessageResponse(task=_task())))

    remote = Remote(responder)
    await remote.adapter(**adapter_kwargs).send(spec, msg, deadline_s=5)
    return remote


@pytest.mark.parametrize(
    ("auth", "header", "expected"),
    [
        (ConnectionAuth(scheme="bearer", token="tok"), "authorization", "Bearer tok"),
        (
            ConnectionAuth(scheme="basic", username="u", password="p"),
            "authorization",
            "Basic " + base64.b64encode(b"u:p").decode(),
        ),
        (
            ConnectionAuth(
                scheme="api_key",
                api_key_location="header",
                api_key_name="X-Api-Key",
                api_key_value="kv",
            ),
            "x-api-key",
            "kv",
        ),
    ],
)
async def test_header_credentials_per_scheme(auth, header, expected):
    remote = await _capture(_spec(auth))
    assert remote.requests[0].headers[header] == expected


async def test_query_key_is_in_the_request_url_and_not_in_headers():
    auth = ConnectionAuth(
        scheme="api_key",
        api_key_location="query",
        api_key_name="key",
        api_key_value=QUERY_KEY,
    )
    remote = await _capture(_spec(auth))
    assert remote.requests[0].url.params["key"] == QUERY_KEY
    assert "authorization" not in remote.requests[0].headers


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("Host", "evil-SECRET-0"),
        ("Proxy-Authorization", "val-SECRET-1"),
        ("X-Key", "a\r\nInjected: 1"),
        ("Bad Name", "val-SECRET-2"),
        ("X-Key", "caf\u0153"),
    ],
)
async def test_invalid_header_api_key_fails_closed_without_calling_the_remote(
    name, value, caplog
):
    auth = ConnectionAuth(
        scheme="api_key",
        api_key_location="header",
        api_key_name=name,
        api_key_value=value,
    )

    async def responder(request, body):
        raise AssertionError("the remote must not be called")

    remote = Remote(responder)
    with caplog.at_level(logging.DEBUG):
        out = await remote.adapter().send(_spec(auth), MSG, deadline_s=5)
    assert out.error_code is A2AErrorCode.A2A_AUTH_FAILED and remote.requests == []
    assert all(value not in r.getMessage() for r in caplog.records)


async def test_no_credentials_means_no_authorization_header():
    remote = await _capture(_spec())
    assert "authorization" not in remote.requests[0].headers
    assert remote.requests[0].headers["accept-encoding"] == "identity"


async def test_history_length_zero_hop_metadata_and_parts_are_sent():
    msg = OutgoingMessage(
        text=USER_TEXT,
        files=(OutgoingFile(name="f.txt", media_type="text/plain", data=b"abc"),),
        context_id="ctx",
        task_id="tsk",
        hop=3,
    )
    remote = await _capture(_spec(), msg)
    params = remote.calls[0][1]
    assert params["configuration"]["historyLength"] == 0
    message = params["message"]
    assert read_hop(message["metadata"]) == 3
    assert A2A_HOP_METADATA_KEY in message["metadata"]
    assert (message["contextId"], message["taskId"], message["role"]) == (
        "ctx",
        "tsk",
        "ROLE_USER",
    )
    assert message["parts"][0]["text"] == USER_TEXT
    file_part = message["parts"][1]
    assert (
        file_part["filename"],
        file_part["mediaType"],
        base64.b64decode(file_part["raw"]),
    ) == ("f.txt", "text/plain", b"abc")


async def test_only_the_pinned_interface_is_used_even_if_the_card_lists_others():
    spec = _spec(
        extra_interfaces=(
            "https://evil.example.test/rpc",
            "https://other.example.test/rpc",
        )
    )
    assert len(spec.card_info.interfaces) == 3
    remote = await _capture(spec)
    assert {str(r.url) for r in remote.requests} == {RPC_URL}


async def test_http_client_is_closed_after_the_call():
    created: list[httpx.AsyncClient] = []

    class Spy(PinnedHttpClientFactory):
        def create(self, spec, *, timeout_s):
            client = super().create(spec, timeout_s=timeout_s)
            created.append(client)
            return client

    async def responder(request, body):
        return _rpc(body, MessageToDict(pb.SendMessageResponse(task=_task())))

    adapter = A2ASdkAdapter(
        Spy(CFG, transport_factory=lambda: httpx.MockTransport(Remote(responder))), CFG
    )
    await adapter.send(_spec(), MSG, deadline_s=5)
    assert len(created) == 1 and created[0].is_closed
    assert created[0].follow_redirects is False


# ------------------------------------------------------------- probe / extended


async def test_probe_ok_on_task_not_found():
    async def responder(request, body):
        assert body["method"] == "GetTask" and body["params"]["id"].startswith(
            "mattin-probe-"
        )
        return _rpc_error(body, -32001)

    result = await Remote(responder).adapter().probe(_spec())
    assert result.ok and result.error_code is None


async def test_probe_maps_401_and_unreachable():
    async def unauthorized(request, body):
        return httpx.Response(401)

    async def down(request, body):
        raise httpx.ConnectError("x")

    assert (
        await Remote(unauthorized).adapter().probe(_spec())
    ).error_code is A2AErrorCode.A2A_AUTH_FAILED
    assert (
        await Remote(down).adapter().probe(_spec())
    ).error_code is A2AErrorCode.A2A_UNREACHABLE


async def test_fetch_extended_card_returns_info_and_canonical_json():
    extended = _card_json(extended=True)
    extended["name"] = "Remote Extended"
    extended["skills"].append(
        {"id": "secret", "name": "Secret", "description": "d", "tags": []}
    )

    async def responder(request, body):
        assert body["method"] == "GetExtendedAgentCard"
        return _rpc(body, extended)

    info, raw = (
        await Remote(responder).adapter().fetch_extended_card(_spec(extended=True))
    )
    assert info.name == "Remote Extended"
    assert [s.id for s in info.skills] == ["s1", "secret"]
    assert raw["name"] == "Remote Extended"


async def test_fetch_extended_card_failure_raises_app_error_with_code():
    async def responder(request, body):
        return httpx.Response(403)

    with pytest.raises(A2AClientAppError) as exc:
        await Remote(responder).adapter().fetch_extended_card(_spec(extended=True))
    assert exc.value.error_code == "A2A_AUTH_FAILED" and exc.value.status_code == 502


# -------------------------------------------------------------------- parse_card


def test_parse_card_v1_normalizes_and_roundtrips():
    card = _card_json()
    card["securitySchemes"] = {
        "k": {"apiKeySecurityScheme": {"location": "header", "name": "X-Key"}},
        "b": {"httpAuthSecurityScheme": {"scheme": "Bearer"}},
    }
    card["securityRequirements"] = [
        {"schemes": {"k": {"list": []}}},
        {"schemes": {"b": {"list": []}}},
    ]
    original = json.dumps(card, sort_keys=True)
    info, raw = parse_card(card)
    assert json.dumps(card, sort_keys=True) == original  # input not mutated
    assert info.name == "Remote" and info.interfaces[0].url == RPC_URL
    assert {
        s.name: (s.kind, s.location, s.param_name, s.http_scheme)
        for s in info.security_schemes
    } == {
        "k": ("api_key", "header", "X-Key", ""),
        "b": ("http", "", "", "bearer"),
    }
    assert info.security_requirements == (("k",), ("b",))
    assert AgentCardInfo.from_dict(json.loads(json.dumps(info.to_dict()))) == info
    assert raw["supportedInterfaces"][0]["url"] == RPC_URL


def test_parse_card_legacy_v03():
    info, raw = parse_card(
        {
            "name": "Old",
            "description": "d",
            "version": "1",
            "url": "https://old.example.test/rpc",
            "protocolVersion": "0.3.0",
            "preferredTransport": "JSONRPC",
            "capabilities": {},
            "defaultInputModes": ["text"],
            "defaultOutputModes": ["text"],
            "skills": [],
        }
    )
    assert info.interfaces[0].url == "https://old.example.test/rpc"
    assert info.interfaces[0].protocol_version == "0.3.0"
    assert raw["supportedInterfaces"][0]["protocolBinding"] == "JSONRPC"


@pytest.mark.parametrize(
    "bad", [{}, {"name": ""}, {"name": 5}, {"name": "x", "skills": "nope"}, []]
)
def test_parse_card_invalid_raises_without_sdk_text(bad):
    with pytest.raises(A2AClientAppError) as exc:
        parse_card(bad)
    assert exc.value.error_code == "A2A_INVALID_CARD"
    assert exc.value.message == MESSAGES[A2AErrorCode.A2A_INVALID_CARD]


# --------------------------------------------------------------- pure functions


def _artifact_event(aid, text, *, append, last):
    return pb.StreamResponse(
        artifact_update=pb.TaskArtifactUpdateEvent(
            task_id="t",
            artifact=pb.Artifact(artifact_id=aid, parts=[pb.Part(text=text)]),
            append=append,
            last_chunk=last,
        )
    )


def test_accumulator_tracks_artifacts_status_and_ids():
    acc = _Accumulator()
    acc.apply(_artifact_event("a", "1", append=False, last=False))
    assert acc.artifacts["a"].complete is True  # a non-append chunk is complete
    acc.apply(_artifact_event("a", "2", append=True, last=False))
    assert (
        acc.artifacts["a"].content.texts == ["1", "2"]
        and acc.artifacts["a"].complete is False
    )
    acc.apply(_artifact_event("a", "3", append=True, last=True))
    assert (
        acc.artifacts["a"].content.texts == ["1", "2", "3"]
        and acc.artifacts["a"].complete is True
    )
    acc.apply(_artifact_event("a", "X", append=False, last=False))  # replace
    assert acc.artifacts["a"].content.texts == ["X"]
    assert acc.task_id == "t" and acc.final_state is None

    acc.apply(
        pb.StreamResponse(
            status_update=pb.TaskStatusUpdateEvent(
                task_id="t",
                context_id="c",
                status=pb.TaskStatus(state=pb.TASK_STATE_COMPLETED),
            )
        )
    )
    assert (acc.context_id, acc.final_state) == ("c", RemoteState.COMPLETED)


def test_accumulator_keeps_no_protobuf_objects():
    acc = _Accumulator()
    acc.apply(_artifact_event("a", "1", append=False, last=True))
    acc.apply(pb.StreamResponse(message=pb.Message(parts=[pb.Part(text="m")])))
    values = [*acc.artifacts["a"].content.texts, *acc.reply.texts]
    assert all(type(v) is str for v in values)


def test_accumulator_message_event_gives_message_outcome():
    acc = _Accumulator()
    acc.apply(
        pb.StreamResponse(
            message=pb.Message(context_id="c", parts=[pb.Part(text="hi")])
        )
    )
    out = acc.to_outcome(None)
    assert (
        out.state is RemoteState.MESSAGE
        and out.texts == ("hi",)
        and out.context_id == "c"
    )


def test_outcome_without_terminal_state_is_a_protocol_error():
    out = _Accumulator().to_outcome(None)
    assert (
        out.state is RemoteState.ERROR
        and out.error_code is A2AErrorCode.A2A_PROTOCOL_ERROR
    )


def test_non_terminal_end_keeps_only_complete_artifacts():
    acc = _Accumulator()
    acc.apply(_artifact_event("done", "ok", append=False, last=True))
    acc.apply(_artifact_event("open", "half", append=False, last=False))
    acc.apply(_artifact_event("open", "-more", append=True, last=False))
    acc.apply(
        pb.StreamResponse(
            status_update=pb.TaskStatusUpdateEvent(
                task_id="t", status=pb.TaskStatus(state=pb.TASK_STATE_WORKING)
            )
        )
    )
    out = acc.to_outcome(None)
    assert out.error_code is A2AErrorCode.A2A_PROTOCOL_ERROR
    assert out.texts == ("ok",) and out.complete_artifacts_only is True


def test_a_reached_final_state_wins_over_a_late_timeout():
    acc = _Accumulator()
    acc.apply(
        pb.StreamResponse(
            status_update=pb.TaskStatusUpdateEvent(
                task_id="t", status=pb.TaskStatus(state=pb.TASK_STATE_COMPLETED)
            )
        )
    )
    out = acc.to_outcome(A2AErrorCode.A2A_TIMEOUT)
    assert out.state is RemoteState.COMPLETED and out.error_code is None


def test_nan_in_a_data_part_is_dropped_not_raised():
    part = pb.Part()
    part.data.struct_value.update({"x": float("nan")})
    good = pb.Part(text="kept")
    acc = _Accumulator()
    acc.apply(pb.StreamResponse(message=pb.Message(parts=[part, good])))
    out = acc.to_outcome(None)
    assert out.texts == ("kept",) and out.data == () and acc.dropped_parts == 1


def test_accumulator_is_linear_for_100k_appended_chunks():
    """Appending is linear: 10x the chunks takes about 10x the time (quadratic would be ~100x).

    A ratio, not a wall-clock bound, so a slow or busy CI runner cannot fail it.
    """
    event = _artifact_event("a", "x", append=True, last=False)

    def run(chunks: int) -> tuple[float, _Accumulator]:
        acc = _Accumulator()
        started = time.perf_counter()
        for _ in range(chunks):
            acc.apply(event)
        return time.perf_counter() - started, acc

    small = min(run(10_000)[0] for _ in range(3))
    large, acc = run(100_000)
    assert len(acc.artifacts["a"].content.texts) == 100_000
    assert large < small * 30, f"10x chunks took {large / small:.1f}x the time"


def test_accumulator_enforces_event_and_part_limits(monkeypatch):
    monkeypatch.setattr(sdk_adapter, "_MAX_STREAM_EVENTS", 3)
    acc = _Accumulator()
    event = _artifact_event("a", "x", append=True, last=False)
    for _ in range(3):
        acc.apply(event)
    with pytest.raises(RemoteCallError) as exc:
        acc.apply(event)
    assert exc.value.code is A2AErrorCode.A2A_RESPONSE_TOO_LARGE

    monkeypatch.setattr(sdk_adapter, "_MAX_STREAM_EVENTS", 100)
    monkeypatch.setattr(sdk_adapter, "_MAX_STREAM_PARTS", 2)
    acc = _Accumulator()
    with pytest.raises(RemoteCallError):
        acc.apply(pb.StreamResponse(message=pb.Message(parts=[pb.Part(text="a")] * 3)))


def _status_error(code: int) -> httpx.HTTPStatusError:
    req = httpx.Request("GET", f"https://x.example.test/?key={QUERY_KEY}")
    return httpx.HTTPStatusError(
        "m", request=req, response=httpx.Response(code, request=req)
    )


def _chained(outer: Exception, cause: BaseException) -> Exception:
    outer.__cause__ = cause
    return outer


@pytest.mark.parametrize(
    ("exc", "code"),
    [
        (SsrfBlockedError("x"), A2AErrorCode.A2A_BLOCKED_DESTINATION),
        (
            _chained(A2AClientError("x"), SsrfBlockedError("x")),
            A2AErrorCode.A2A_BLOCKED_DESTINATION,
        ),
        (
            _chained(A2AClientError("x"), _status_error(401)),
            A2AErrorCode.A2A_AUTH_FAILED,
        ),
        (
            _chained(A2AClientError("x"), _status_error(403)),
            A2AErrorCode.A2A_AUTH_FAILED,
        ),
        (
            _chained(A2AClientError("x"), _status_error(500)),
            A2AErrorCode.A2A_UNREACHABLE,
        ),
        (
            _chained(A2AClientError("x"), ResponseTooLargeError("x")),
            A2AErrorCode.A2A_RESPONSE_TOO_LARGE,
        ),
        (A2AClientTimeoutError("x"), A2AErrorCode.A2A_TIMEOUT),
        (TimeoutError(), A2AErrorCode.A2A_TIMEOUT),
        (
            _chained(A2AClientError("x"), httpx.ConnectError("x")),
            A2AErrorCode.A2A_UNREACHABLE,
        ),
        (TaskNotFoundError("x"), A2AErrorCode.A2A_CONTEXT_REJECTED),
        (InvalidParamsError("x"), A2AErrorCode.A2A_CONTEXT_REJECTED),
        (A2AClientError("x"), A2AErrorCode.A2A_PROTOCOL_ERROR),
        (FetchUnresolvableError("x"), A2AErrorCode.A2A_UNREACHABLE),
        (UnsupportedContentEncodingError("x"), A2AErrorCode.A2A_PROTOCOL_ERROR),
        (json.JSONDecodeError("x", "", 0), A2AErrorCode.A2A_PROTOCOL_ERROR),
        (ValueError("x"), None),
        (TypeError("x"), None),
        (AttributeError("x"), None),
    ],
)
def test_map_exception(exc, code):
    assert _map_exception(exc) is code


def test_map_exception_survives_a_cause_cycle():
    a, b = A2AClientError("a"), ValueError("b")
    a.__cause__, b.__cause__ = b, a
    assert _map_exception(a) is A2AErrorCode.A2A_PROTOCOL_ERROR


# ------------------------------------------------------------ http / types / errors


async def test_byte_capped_transport_rejects_declared_overflow_and_passes_small_bodies():
    def handler(request):
        if request.url.path == "/declared":
            return httpx.Response(
                200, headers={"content-length": "5000"}, content=b"x" * 5000
            )
        return httpx.Response(200, content=b"x" * 100)

    transport = ByteCappedTransport(httpx.MockTransport(handler), 1000)
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(ResponseTooLargeError):
            await client.get("https://a.example.test/declared")
        assert (await client.get("https://a.example.test/ok")).content == b"x" * 100


def test_auth_query_only_for_query_api_key():
    q = ConnectionAuth(
        scheme="api_key", api_key_location="query", api_key_name="k", api_key_value="v"
    )
    assert auth_query(q) == {"k": "v"} and auth_headers(q) == {}
    assert auth_query(ConnectionAuth(scheme="bearer", token="t")) == {}


def test_connection_auth_repr_hides_secrets():
    auth = ConnectionAuth(
        scheme="basic",
        username="user-1",
        password="pw-secret",
        token="tk",
        api_key_value="kv",
    )
    text = repr(auth)
    assert (
        "pw-secret" not in text
        and "user-1" not in text
        and "tk" not in text
        and "kv" not in text
    )
    assert "basic" in text


def test_every_error_code_has_a_message_and_a_status():
    for code in A2AErrorCode:
        assert code in MESSAGES and code in HTTP_STATUS
        assert "http" not in MESSAGES[code].lower()
    assert HTTP_STATUS[A2AErrorCode.A2A_NAME_CONFLICT] == 409
    assert HTTP_STATUS[A2AErrorCode.A2A_CONNECTION_NOT_FOUND] == 400
    assert HTTP_STATUS[A2AErrorCode.A2A_CLIENT_DISABLED] == 503


def test_only_sdk_adapter_imports_the_sdk():
    package = Path(sdk_adapter.__file__).parent
    backend = package.parent.parent
    pattern = re.compile(r"^\s*(from|import)\s+a2a(\.|\s|$)", re.MULTILINE)
    files = [p for p in package.glob("*.py") if p.name != "sdk_adapter.py"]
    files += list((backend / "tools").rglob("*.py")) + list(
        (backend / "routers" / "internal").rglob("*.py")
    )
    assert files
    assert [str(p) for p in files if pattern.search(p.read_text())] == []


async def test_input_required_status_message_file_part_reaches_the_outcome():
    task = _task(pb.TASK_STATE_INPUT_REQUIRED, status_text="send me the form")
    task.status.message.parts.append(
        pb.Part(raw=b"form", filename="form.txt", media_type="text/plain")
    )
    task.artifacts.append(
        pb.Artifact(
            artifact_id="a1",
            parts=[pb.Part(url="data:text/plain;base64,aGk=", filename="art.txt")],
        )
    )

    async def responder(request, body):
        return _rpc(body, MessageToDict(pb.SendMessageResponse(task=task)))

    out = await Remote(responder).adapter().send(_spec(), MSG, deadline_s=5)

    assert out.state is RemoteState.INPUT_REQUIRED
    assert out.status_text == "send me the form"
    assert [f.name for f in out.files] == ["art.txt", "form.txt"]  # artifacts first, then the status message's
    assert out.files[1].raw == b"form"


async def test_streamed_status_message_file_part_reaches_the_outcome():
    status = pb.StreamResponse(
        status_update=pb.TaskStatusUpdateEvent(
            task_id="t1",
            context_id="c1",
            status=pb.TaskStatus(
                state=pb.TASK_STATE_INPUT_REQUIRED,
                message=pb.Message(
                    parts=[pb.Part(raw=b"x", filename="s.txt", media_type="text/plain")]
                ),
            ),
        )
    )

    async def responder(request, body):
        return _sse_response(pb.StreamResponse(task=_task(pb.TASK_STATE_SUBMITTED)), status)

    out = await Remote(responder).adapter().send(_spec(streaming=True), MSG, deadline_s=5)
    assert out.state is RemoteState.INPUT_REQUIRED
    assert [f.name for f in out.files] == ["s.txt"]
