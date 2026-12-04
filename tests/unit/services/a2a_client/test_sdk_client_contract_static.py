"""Static (no network) half of the a2a-sdk client contract suite for ``services/a2a_client`` (NFR-10, FR-4).

``a2a-sdk`` is exact-pinned, and ``sdk_adapter.py`` relies on its client surface. This suite checks the
installed SDK's version and shape. The behavioural half (a real in-process SDK server) lives in
``tests/integration/a2a_client/test_sdk_client_contract.py``.
"""

from __future__ import annotations

import dataclasses
import importlib.metadata
import inspect

import httpx
import pytest
from a2a.client import (
    ClientCallContext,
    ClientCallInterceptor,
    ClientConfig,
    ClientFactory,
)
from a2a.client.card_resolver import parse_agent_card
from a2a.client.client import Client
from a2a.client.errors import A2AClientError, A2AClientTimeoutError
from a2a.client.interceptors import AfterArgs, BeforeArgs
from a2a.types import a2a_pb2 as pb
from a2a.utils.errors import A2AError, InvalidParamsError, TaskNotFoundError
from services.a2a_client import sdk_adapter
from services.a2a_client.codes import A2AErrorCode
from services.a2a_client.types import AuthScheme, ConnectionAuth

_MSG = "a2a-sdk client contract changed; review services/a2a_client/sdk_adapter.py before bumping the pin"


def _params(fn) -> list[str]:
    return list(inspect.signature(fn).parameters)


def test_pinned_version():
    assert importlib.metadata.version("a2a-sdk") == "1.2.2", _MSG


def test_client_factory_signatures():
    assert _params(ClientFactory.__init__) == ["self", "config"], _MSG
    assert _params(ClientFactory.create) == ["self", "card", "interceptors"], _MSG
    assert not hasattr(ClientFactory, "connect"), _MSG  # plan S-1: absent in 1.2.2


def test_interceptor_contract():
    assert _params(ClientCallInterceptor.before) == ["self", "args"], _MSG
    assert _params(ClientCallInterceptor.after) == ["self", "args"], _MSG
    assert inspect.iscoroutinefunction(ClientCallInterceptor.before), _MSG
    assert inspect.iscoroutinefunction(ClientCallInterceptor.after), _MSG
    assert "context" in {f.name for f in dataclasses.fields(BeforeArgs)}, _MSG
    assert "context" in {f.name for f in dataclasses.fields(AfterArgs)}, _MSG


@pytest.mark.parametrize(
    ("name", "is_gen", "params"),
    [
        ("send_message", True, ["self", "request", "context"]),
        ("cancel_task", False, ["self", "request", "context"]),
        ("get_task", False, ["self", "request", "context"]),
        (
            "get_extended_agent_card",
            False,
            ["self", "request", "context", "signature_verifier"],
        ),
        ("close", False, ["self"]),
    ],
)
def test_client_methods(name, is_gen, params):
    method = getattr(Client, name)
    assert _params(method) == params, _MSG
    if is_gen:
        assert inspect.isasyncgenfunction(method), _MSG
    else:
        assert inspect.iscoroutinefunction(method), _MSG


def test_part_is_a_oneof_with_expected_fields():
    fields = {f.name for f in pb.Part.DESCRIPTOR.fields}
    assert {"text", "raw", "url", "data", "filename", "media_type"} <= fields, _MSG
    (oneof,) = pb.Part.DESCRIPTOR.oneofs
    assert oneof.name == "content", _MSG
    assert {f.name for f in oneof.fields} == {"text", "raw", "url", "data"}, _MSG
    part = pb.Part(raw=b"x", filename="f", media_type="a/b")
    assert part.WhichOneof("content") == "raw", _MSG
    assert isinstance(part.raw, bytes), _MSG


def test_task_state_names():
    names = set(pb.TaskState.keys())
    assert {
        "TASK_STATE_UNSPECIFIED",
        "TASK_STATE_SUBMITTED",
        "TASK_STATE_WORKING",
        "TASK_STATE_COMPLETED",
        "TASK_STATE_FAILED",
        "TASK_STATE_CANCELED",
        "TASK_STATE_INPUT_REQUIRED",
        "TASK_STATE_REJECTED",
        "TASK_STATE_AUTH_REQUIRED",
    } <= names, _MSG


def test_request_and_message_fields_the_adapter_sets():
    msg_fields = {f.name for f in pb.Message.DESCRIPTOR.fields}
    assert {"role", "message_id", "context_id", "task_id", "parts", "metadata"} <= (
        msg_fields
    ), _MSG
    cfg_fields = {f.name for f in pb.SendMessageConfiguration.DESCRIPTOR.fields}
    assert "history_length" in cfg_fields, _MSG
    assert "id" in {f.name for f in pb.CancelTaskRequest.DESCRIPTOR.fields}, _MSG
    assert "id" in {f.name for f in pb.GetTaskRequest.DESCRIPTOR.fields}, _MSG
    assert pb.Role.ROLE_USER == 1, _MSG
    stream_oneof = {f.name for f in pb.StreamResponse.DESCRIPTOR.fields}
    assert {"task", "message", "status_update", "artifact_update"} <= stream_oneof, _MSG
    upd = {f.name for f in pb.TaskArtifactUpdateEvent.DESCRIPTOR.fields}
    assert {"append", "last_chunk", "artifact", "task_id", "context_id"} <= upd, _MSG


def test_error_class_hierarchy():
    assert issubclass(TaskNotFoundError, A2AError), _MSG
    assert issubclass(InvalidParamsError, A2AError), _MSG
    assert issubclass(A2AClientTimeoutError, A2AClientError), _MSG


def test_adapter_maps_sdk_errors_to_stable_codes():
    assert (
        sdk_adapter._map_exception(TaskNotFoundError())
        == A2AErrorCode.A2A_CONTEXT_REJECTED
    ), _MSG
    assert (
        sdk_adapter._map_exception(InvalidParamsError())
        == A2AErrorCode.A2A_CONTEXT_REJECTED
    ), _MSG
    assert (
        sdk_adapter._map_exception(A2AClientTimeoutError("t"))
        == A2AErrorCode.A2A_TIMEOUT
    ), _MSG


async def test_real_factory_builds_a_client_and_interceptor_mutates_context():
    card = parse_agent_card(dict(_V03_CARD))
    http = httpx.AsyncClient()
    interceptor = sdk_adapter.StaticCredentialInterceptor(
        ConnectionAuth(scheme=AuthScheme.BEARER, token="tok")
    )
    client = ClientFactory(
        ClientConfig(
            httpx_client=http, streaming=True, supported_protocol_bindings=["JSONRPC"]
        )
    ).create(card, [interceptor])
    try:
        assert isinstance(client, Client), _MSG
        args = BeforeArgs(
            input=pb.SendMessageRequest(),
            method="SendMessage",
            agent_card=card,
            context=None,
        )
        await interceptor.before(args)
        assert isinstance(args.context, ClientCallContext), _MSG
        assert args.context.service_parameters == {"Authorization": "Bearer tok"}, _MSG
    finally:
        await client.close()
        await http.aclose()


_V03_CARD = {
    "name": "Legacy",
    "description": "d",
    "url": "https://legacy.example.test/rpc",
    "preferredTransport": "JSONRPC",
    "protocolVersion": "0.3.0",
    "version": "1",
    "capabilities": {"streaming": False},
    "defaultInputModes": ["text/plain"],
    "defaultOutputModes": ["text/plain"],
    "skills": [{"id": "s", "name": "S", "description": "d", "tags": ["t"]}],
}


def test_parse_agent_card_maps_v03_card_to_one_jsonrpc_interface():
    card = parse_agent_card(dict(_V03_CARD))
    assert len(card.supported_interfaces) == 1, _MSG
    (iface,) = card.supported_interfaces
    assert iface.url == "https://legacy.example.test/rpc", _MSG
    assert iface.protocol_binding == "JSONRPC", _MSG
    assert iface.protocol_version == "0.3.0", _MSG
    assert card.name == "Legacy", _MSG


def test_parse_agent_card_defaults_missing_protocol_version_to_03():
    data = {k: v for k, v in _V03_CARD.items() if k != "protocolVersion"}
    (iface,) = parse_agent_card(data).supported_interfaces
    assert iface.protocol_version == "0.3.0", _MSG


def test_adapter_parse_card_normalizes_v03_card():
    info, canonical = sdk_adapter.parse_card(dict(_V03_CARD))
    assert info.interfaces[0].protocol_version == "0.3.0", _MSG
    assert canonical["supportedInterfaces"][0]["protocolBinding"] == "JSONRPC", _MSG
