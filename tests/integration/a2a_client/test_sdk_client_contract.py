"""Behavioural half of the a2a-sdk client contract suite for ``services/a2a_client`` (NFR-10, FR-4, AC-49).

``sdk_adapter.py`` drives the *installed* SDK client against a real in-process SDK server
(``DefaultRequestHandlerV2`` + ``InMemoryTaskStore`` + the SDK JSON-RPC routes) through
``httpx.ASGITransport``: nothing about the SDK is mocked. No database is needed. The server and its
fixtures live in ``conftest.py`` (shared with the scripted-remote suite).

Every assertion message says the contract changed and points at the adapter to review before the
``a2a-sdk`` pin is bumped. The static half lives in
``tests/unit/services/a2a_client/test_sdk_client_contract_static.py``.
"""

from __future__ import annotations

import asyncio

import pytest
from a2a.types import a2a_pb2 as pb
from a2a.utils.errors import TaskNotFoundError
from services.a2a_client.codes import A2AErrorCode
from services.a2a_client.types import (
    AuthScheme,
    ConnectionAuth,
    OutgoingFile,
    OutgoingMessage,
    RemoteState,
)
from utils.a2a_hops import A2A_HOP_METADATA_KEY

from tests.integration.a2a_client.conftest import (
    make_spec as _spec,
)
from tests.integration.a2a_client.conftest import (
    serve as _serve,
)

pytestmark = pytest.mark.integration

_MSG = "a2a-sdk client contract changed; review services/a2a_client/sdk_adapter.py before bumping the pin"

# ------------------------------------------------------------------------ tests


class TestSend:
    @pytest.mark.parametrize("streaming", [True, False])
    async def test_chunked_artifact_is_assembled(self, make_remote, streaming):
        remote = make_remote()
        out = await remote.adapter().send(
            _spec(streaming=streaming), OutgoingMessage(text="chunks"), deadline_s=10
        )
        assert out.error_code is None, _MSG
        assert out.state == RemoteState.COMPLETED, _MSG
        assert "".join(out.texts) == "hello", _MSG
        assert out.task_id and out.context_id, _MSG

    async def test_request_carries_hop_metadata_and_files(self, make_remote):
        remote = make_remote()
        msg = OutgoingMessage(
            text="plain",
            hop=3,
            files=(
                OutgoingFile(name="in.txt", media_type="text/plain", data=b"payload"),
            ),
        )
        await remote.adapter().send(_spec(), msg, deadline_s=10)
        (received,) = remote.executor.received
        assert received.parts[0].text == "plain", _MSG
        file_part = received.parts[1]
        assert file_part.WhichOneof("content") == "raw", _MSG
        assert (bytes(file_part.raw), file_part.filename, file_part.media_type) == (
            b"payload",
            "in.txt",
            "text/plain",
        ), _MSG
        assert received.metadata[A2A_HOP_METADATA_KEY] == 3, _MSG

    @pytest.mark.parametrize("streaming", [True, False])
    async def test_raw_and_url_parts_become_remote_file_parts(
        self, make_remote, streaming
    ):
        remote = make_remote()
        out = await remote.adapter().send(
            _spec(streaming=streaming), OutgoingMessage(text="files"), deadline_s=10
        )
        assert out.state == RemoteState.COMPLETED, _MSG
        assert out.texts == ("see files",), _MSG
        by_name = {f.name: f for f in out.files}
        assert by_name["a.bin"].raw == b"\x00\x01raw", _MSG
        assert by_name["a.bin"].media_type == "application/octet-stream", _MSG
        assert by_name["a.bin"].url is None, _MSG
        assert by_name["b.txt"].url == "https://files.example.test/b.txt", _MSG
        assert by_name["b.txt"].raw is None, _MSG

    @pytest.mark.parametrize("streaming", [True, False])
    async def test_input_required_then_continuation_on_same_task(
        self, make_remote, streaming
    ):
        remote = make_remote()
        adapter = remote.adapter()
        spec = _spec(streaming=streaming)
        first = await adapter.send(spec, OutgoingMessage(text="ask"), deadline_s=10)
        assert first.state == RemoteState.INPUT_REQUIRED, _MSG
        assert first.status_text == "need more", _MSG
        assert first.task_id and first.context_id, _MSG

        second = await adapter.send(
            spec,
            OutgoingMessage(
                text="answer", task_id=first.task_id, context_id=first.context_id
            ),
            deadline_s=10,
        )
        assert second.error_code is None, _MSG
        assert second.state == RemoteState.COMPLETED, _MSG
        assert second.task_id == first.task_id, _MSG
        assert second.context_id == first.context_id, _MSG
        assert second.texts == ("echo:answer",), _MSG

    async def test_timeout_on_streaming_remote_cancels_the_working_task(
        self, make_remote
    ):
        remote = make_remote()
        async with _serve(remote) as base:
            out = await remote.adapter(real_socket=True).send(
                _spec(streaming=True, base=base),
                OutgoingMessage(text="hang"),
                deadline_s=2.5,
            )
        assert out.state == RemoteState.TIMEOUT, _MSG
        assert out.error_code == A2AErrorCode.A2A_TIMEOUT, _MSG
        assert out.task_id, _MSG  # streaming reveals the task id early
        assert out.cancel_attempted is True, _MSG
        task = await remote.task(out.task_id)
        assert task.status.state == pb.TASK_STATE_CANCELED, _MSG
        await asyncio.wait_for(remote.executor.cancelled.wait(), timeout=5)
        assert remote.executor.cancelled.is_set(), _MSG

    async def test_interceptor_headers_reach_the_server(self, make_remote):
        remote = make_remote()
        auth = ConnectionAuth(scheme=AuthScheme.BEARER, token="tok-123")
        await remote.adapter().send(
            _spec(auth=auth), OutgoingMessage(text="chunks"), deadline_s=10
        )
        assert remote.requests, _MSG
        assert all(
            h.get("authorization") == "Bearer tok-123" for _, h in remote.requests
        ), _MSG
        assert all(h.get("a2a-version") == "1.0" for _, h in remote.requests), _MSG

        remote = make_remote()
        api = ConnectionAuth(
            scheme=AuthScheme.API_KEY,
            api_key_location="header",
            api_key_name="X-Api-Key",
            api_key_value="k-1",
        )
        await remote.adapter().send(
            _spec(auth=api, streaming=False),
            OutgoingMessage(text="chunks"),
            deadline_s=10,
        )
        assert all(h.get("x-api-key") == "k-1" for _, h in remote.requests), _MSG

    async def test_v03_remote_works_through_the_compat_transport(self, make_remote):
        remote = make_remote(compat_v03=True)
        for streaming in (True, False):
            spec = _spec(version="0.3.0", streaming=streaming)
            assert spec.rpc_protocol_version == "0.3.0", _MSG
            out = await remote.adapter().send(
                spec, OutgoingMessage(text="chunks"), deadline_s=10
            )
            assert out.error_code is None, _MSG
            assert out.state == RemoteState.COMPLETED, _MSG
            assert "".join(out.texts) == "hello", _MSG
        # The SDK picked its legacy (v0.3) JSON-RPC transport, not the v1.0 one.
        assert {h.get("a2a-version") for _, h in remote.requests} == {"0.3"}, _MSG


class TestProbeAndCard:
    async def test_probe_is_accepted_by_task_not_found(self, make_remote):
        remote = make_remote()
        result = await remote.adapter().probe(_spec())
        assert result.ok is True and result.error_code is None, _MSG
        # The probe must not create anything on the remote.
        assert remote.executor.received == [], _MSG

    async def test_premise_get_task_unknown_id_is_task_not_found(self, make_remote):
        """Premise of the probe: an unknown id makes the SDK server raise TaskNotFoundError."""
        with pytest.raises(TaskNotFoundError):
            await make_remote().task("mattin-probe-unknown")

    async def test_extended_agent_card(self, make_remote):
        remote = make_remote(extended=True)
        info, raw = await remote.adapter().fetch_extended_card(_spec(extended=True))
        assert info.name == "Extended Card", _MSG
        assert raw["name"] == "Extended Card", _MSG
        assert info.skills and info.skills[0].id == "s", _MSG


_FAULTS = {
    "401": (401, b'{"error":"unauthorized"}'),
    "500": (500, b"oops"),
    "malformed": (200, b"this is not json"),
}


class TestErrorMapping:
    """Real SDK client + real wire faults -> stable codes, never an exception."""

    async def test_http_401_maps_to_auth_failed_for_probe_and_send(self, make_remote):
        remote = make_remote()
        remote.fault = _FAULTS["401"]
        adapter = remote.adapter()
        for streaming in (True, False):
            spec = _spec(streaming=streaming)
            probe = await adapter.probe(spec)
            assert probe.ok is False, _MSG
            assert probe.error_code == A2AErrorCode.A2A_AUTH_FAILED, _MSG
            out = await adapter.send(spec, OutgoingMessage(text="x"), deadline_s=10)
            assert out.state == RemoteState.ERROR, _MSG
            assert out.error_code == A2AErrorCode.A2A_AUTH_FAILED, _MSG

    @pytest.mark.parametrize("fault", ["500", "malformed"])
    async def test_server_failure_maps_to_a_code_without_raising(
        self, make_remote, fault
    ):
        remote = make_remote()
        remote.fault = _FAULTS[fault]
        adapter = remote.adapter()
        allowed = {A2AErrorCode.A2A_UNREACHABLE, A2AErrorCode.A2A_PROTOCOL_ERROR}
        for streaming in (True, False):
            spec = _spec(streaming=streaming)
            probe = await adapter.probe(spec)
            assert probe.ok is False and probe.error_code in allowed, _MSG
            out = await adapter.send(spec, OutgoingMessage(text="x"), deadline_s=10)
            assert out.state == RemoteState.ERROR, _MSG
            assert out.error_code in allowed, _MSG

    @pytest.mark.parametrize(
        ("command", "state"),
        [
            ("fail", RemoteState.FAILED),
            ("authreq", RemoteState.AUTH_REQUIRED),
            ("reject", RemoteState.REJECTED),
        ],
    )
    @pytest.mark.parametrize("streaming", [True, False])
    async def test_terminal_and_interrupted_states(
        self, make_remote, command, state, streaming
    ):
        remote = make_remote()
        out = await remote.adapter().send(
            _spec(streaming=streaming), OutgoingMessage(text=command), deadline_s=10
        )
        assert out.error_code is None, _MSG
        assert out.state == state, _MSG
        assert out.task_id, _MSG
