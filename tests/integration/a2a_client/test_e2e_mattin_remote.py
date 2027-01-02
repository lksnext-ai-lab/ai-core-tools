"""End-to-end: a local agent calls a remote Mattin agent through Mattin's own A2A server (step_018).

See ``_e2e_support.py`` for what is real and what is faked. Mattin's A2A server never emits ``input-required``
(approval pauses are rejected on that channel), so the ``input-required`` continuation is covered against a
scripted SDK remote in ``test_scripted_remote.py`` (step_019, spec gap G-1).

Scenarios: (a) round trip, streaming and not; (b) files sent; (c) files received; (d) human approval;
(e) kill switch; (f) hop loop; (g) connection deleted mid-life; (h) verification columns untouched.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from datetime import datetime
from pathlib import Path

import pytest
from db.database import SessionLocal
from models.app_collaborator import (
    AppCollaborator,
    CollaborationRole,
    CollaborationStatus,
)
from models.hitl_approval import ApprovalChannel
from models.user import User
from services.agent_streaming_service import AgentStreamingService
from services.file_management_service import FileManagementService
from sqlalchemy import text
from utils.local_auth_tokens import mint_access_token

from tests.integration.a2a_client._e2e_support import (
    clear_caches,
    done_event,
    echo_script,
)

pytestmark = pytest.mark.integration

TOOL = "a2a_Remote_Mattin"


# --------------------------------------------------------------------------- helpers


def _done(events: list[dict]) -> dict:
    done = [e for e in events if e["type"] == "done"]
    assert done, [e["type"] for e in events]
    return done[-1]["data"]


def _file_script(e2e, name: str, content: bytes, text_: str = "made a file"):
    """Remote script: registers a produced file in the remote turn's own session and reports it."""

    async def script(entry, kwargs):
        cid = entry["conversation_id"]
        fms = FileManagementService()
        assert cid  # the remote agent has memory, so its output goes to the conversation's workspace
        folder = os.path.join(fms.tmp_base_folder, "conversations", str(cid), "output")
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, name)
        await asyncio.to_thread(Path(path).write_bytes, content)
        ref = await fms.register_output_file(
            path, e2e.remote_agent_id, entry["user_context"], str(cid) if cid else None
        )
        assert ref is not None
        yield done_event(text_, cid, [{"file_id": ref.file_id, "filename": name}])

    return script


def _second_member(e2e, role=CollaborationRole.VIEWER) -> dict:
    """Another committed user of the same App (so only the file's owner differs) and its bearer headers."""
    with SessionLocal() as s:
        user = User(
            email=f"e2e-other-{uuid.uuid4().hex[:8]}@example.com",
            name="Other",
            is_active=True,
            platform_role="editor",
        )
        s.add(user)
        s.flush()
        s.add(
            AppCollaborator(
                app_id=e2e.app_id,
                user_id=user.user_id,
                role=role,
                invited_by=e2e.user_id,
                status=CollaborationStatus.ACCEPTED,
                accepted_at=datetime.now(),
            )
        )
        s.commit()
        uid, email = user.user_id, user.email
    token, _ = mint_access_token(uid, email, "Other")
    return {"id": uid, "headers": {"Authorization": f"Bearer {token}"}}


def _drop_user(user_id: int) -> None:
    with SessionLocal() as s:
        s.execute(
            text('DELETE FROM "AppCollaborator" WHERE user_id = :u'), {"u": user_id}
        )
        s.execute(text('DELETE FROM "User" WHERE user_id = :u'), {"u": user_id})
        s.commit()


@pytest.fixture
def other_member(e2e):
    member = _second_member(e2e)
    yield member
    _drop_user(member["id"])


def _context_rows(connection_id: int) -> list[tuple]:
    with SessionLocal() as s:
        return list(
            s.execute(
                text(
                    "SELECT conversation_id, remote_context_id, pending_task_id FROM a2a_connection_context WHERE connection_id = :c"
                ),
                {"c": connection_id},
            )
        )


def _a2a_hops(e2e) -> list[float]:
    hops = []
    for req in e2e.rec.a2a_rpc_posts():
        body = json.loads(req["body"])
        msg = (body.get("params") or {}).get("message") or {}
        hops.append((msg.get("metadata") or {}).get("mattin.ai/hop"))
    return hops


# --------------------------------------------------------------------------- (a) round trip


class TestRoundTrip:
    def test_non_streaming_chat_completes_with_the_remote_text(self, e2e):
        local = e2e.make_agent("local", has_memory=True)
        conn = e2e.make_connection(link_to=[local])
        e2e.fake_llm(TOOL, message="hello remote")
        e2e.script_remote(echo_script())

        resp = e2e.chat(local)

        assert resp.status_code == 200, resp.text
        answer = resp.json()["response"]
        assert "REMOTE-SAYS hello remote" in answer
        assert TOOL in e2e.rec.llm_bound[0]
        assert [c["message"] for c in e2e.rec.remote_calls] == ["hello remote"]
        assert len(e2e.rec.a2a_rpc_posts()) == 1
        assert _a2a_hops(e2e) == [1.0]  # the call carries its hop count
        # The agent has memory: the remote context is remembered for this conversation and connection.
        rows = _context_rows(conn)
        assert [r[0] for r in rows] == [resp.json()["conversation_id"]]
        assert rows[0][2] is None  # a completed task leaves no pending task id

    def test_streaming_chat_completes_with_the_remote_text(self, e2e):
        local = e2e.make_agent("local", has_memory=True)
        e2e.make_connection(link_to=[local])
        e2e.fake_llm(TOOL, message="hello streaming")
        e2e.script_remote(echo_script())

        events = e2e.chat_stream(local)

        types = [e["type"] for e in events]
        assert "tool_start" in types and "tool_end" in types and types[-1] == "done"
        tool_end = next(e for e in events if e["type"] == "tool_end")
        assert "REMOTE-SAYS hello streaming" in tool_end["data"]["tool_output"]
        assert "REMOTE-SAYS hello streaming" in _done(events)["response"]
        assert len(e2e.rec.a2a_rpc_posts()) == 1

    def test_a_follow_up_turn_reuses_the_remote_context(self, e2e):
        local = e2e.make_agent("local", has_memory=True)
        conn = e2e.make_connection(link_to=[local])
        e2e.fake_llm(TOOL, message="first")
        e2e.script_remote(echo_script())
        first = e2e.chat(local).json()
        e2e.fake_llm(TOOL, message="second")

        second = e2e.chat(local, conversation_id=first["conversation_id"])

        assert second.status_code == 200, second.text
        assert len(_context_rows(conn)) == 1
        bodies = [
            json.loads(r["body"])["params"]["message"] for r in e2e.rec.a2a_rpc_posts()
        ]
        assert "contextId" not in bodies[0]
        assert bodies[1]["contextId"] == _context_rows(conn)[0][1]

    def test_an_agent_without_memory_writes_no_context_row(self, e2e):
        local = e2e.make_agent("local", has_memory=False)
        conn = e2e.make_connection(link_to=[local])
        e2e.fake_llm(TOOL, message="stateless")
        e2e.script_remote(echo_script())

        resp = e2e.chat(local)

        assert resp.status_code == 200, resp.text
        assert "REMOTE-SAYS stateless" in resp.json()["response"]
        assert _context_rows(conn) == []


# --------------------------------------------------------------------------- (b) files sent


class TestFilesSent:
    def test_a_conversation_file_reaches_the_remote_as_an_inline_part(self, e2e):
        local = e2e.make_agent("local", has_memory=True)
        e2e.make_connection(link_to=[local], send_files=True)
        e2e.fake_llm("")  # no delegation while the conversation and its file are set up
        cid = e2e.chat(local, "hi").json()["conversation_id"]
        assert (
            e2e.upload_conversation_file(
                local, cid, "notes.txt", b"notes body"
            ).status_code
            == 200
        )
        e2e.fake_llm(TOOL, message="read it", files=["notes.txt"])
        e2e.script_remote(echo_script())

        resp = e2e.chat(local, "go", conversation_id=cid)

        assert resp.status_code == 200, resp.text
        refs = e2e.rec.remote_calls[0]["file_references"]
        assert [r.filename for r in refs] == ["notes.txt"]
        assert refs[0].content == "notes body"
        body = e2e.rec.a2a_rpc_posts()[0]["body"].decode()
        parts = json.loads(body)["params"]["message"]["parts"]
        file_part = next(p for p in parts if "filename" in p)
        assert (
            file_part["filename"] == "notes.txt" and "raw" in file_part
        )  # inline bytes
        assert "url" not in file_part
        assert (
            "/static/" not in body and "sig=" not in body
        )  # no Mattin URL leaves the platform

    def test_a_missing_file_is_refused_without_calling_the_remote(self, e2e):
        local = e2e.make_agent("local", has_memory=True)
        e2e.make_connection(link_to=[local], send_files=True)
        e2e.fake_llm(TOOL, message="read it", files=["absent.txt"])
        e2e.script_remote(echo_script())

        resp = e2e.chat(local)

        assert resp.status_code == 200, resp.text
        assert "A2A_FILE_NOT_FOUND" in resp.json()["response"]
        assert e2e.rec.a2a_rpc_posts() == [] and e2e.rec.remote_calls == []


# --------------------------------------------------------------------------- (c) files received


class TestFilesReceived:
    def _turn_with_file(self, e2e, monkeypatch, *, inline: bool):
        if not inline:
            monkeypatch.setenv(
                "A2A_INLINE_FILE_MAX_BYTES", "4"
            )  # every file goes out as a signed URL
            clear_caches()
        local = e2e.make_agent("local", has_memory=True)
        conn = e2e.make_connection(link_to=[local])
        e2e.fake_llm(TOOL, message="make a report")
        e2e.script_remote(_file_script(e2e, "report.txt", b"remote produced"))
        events = e2e.chat_stream(local, "go")
        return local, conn, events

    @pytest.mark.parametrize("inline", [True, False], ids=["inline", "signed_url"])
    def test_the_produced_file_lands_in_the_turn_and_the_conversation(
        self, e2e, monkeypatch, inline
    ):
        local, _, events = self._turn_with_file(e2e, monkeypatch, inline=inline)

        done = _done(events)
        assert [f["filename"] for f in done["files"]] == ["report.txt"]
        assert "report.txt" in done["response"]
        cid = next(e for e in events if e["type"] == "metadata")["data"][
            "conversation_id"
        ]
        listing = e2e.tc.get(
            f"/internal/apps/{e2e.app_id}/agents/{local}/files?conversation_id={cid}",
            headers=e2e.headers,
        )
        assert listing.status_code == 200, listing.text
        files = listing.json()["files"]
        assert [f["filename"] for f in files] == ["report.txt"]
        saved = os.path.join(
            FileManagementService().tmp_base_folder, files[0]["file_path"]
        )
        with open(saved, "rb") as fh:
            assert fh.read() == b"remote produced"
        # The URL form went through the test downloader (the signed /static URL of the remote's file).
        assert bool(e2e.rec.downloads) is (not inline)
        if not inline:
            assert "/static/" in e2e.rec.downloads[0] and "sig=" in e2e.rec.downloads[0]

    def test_only_the_owner_can_list_or_download_the_received_file(
        self, e2e, other_member, monkeypatch
    ):
        local, _, events = self._turn_with_file(e2e, monkeypatch, inline=True)
        cid = next(e for e in events if e["type"] == "metadata")["data"][
            "conversation_id"
        ]
        url = f"/internal/apps/{e2e.app_id}/agents/{local}/files?conversation_id={cid}"
        owner_listing = e2e.tc.get(url, headers=e2e.headers).json()["files"]

        stranger = e2e.tc.get(url, headers=other_member["headers"])

        assert (
            stranger.status_code == 404
        )  # another member cannot even see the conversation
        assert owner_listing[0]["filename"] == "report.txt"
        # The stored path is not publicly readable: /static needs the signature bound to its owner.
        assert e2e.tc.get(f"/static/{owner_listing[0]['file_path']}").status_code == 403
        assert (
            e2e.tc.get(
                f"/static/{owner_listing[0]['file_path']}?user=someone&sig=deadbeef"
            ).status_code
            == 403
        )


# --------------------------------------------------------------------------- (d) human approval


class TestHumanApproval:
    def test_the_interactive_route_pauses_and_runs_after_approval(self, e2e):
        local = e2e.make_agent("local", has_memory=True)
        e2e.make_connection(link_to=[local], send_files=True)
        e2e.add_hitl(local, [TOOL])
        e2e.fake_llm(TOOL, message="needs approval", files=[])
        e2e.script_remote(echo_script())

        events = e2e.chat_stream(local)

        interrupt = next(e for e in events if e["type"] == "hitl_interrupt")["data"]
        assert (
            e2e.rec.remote_calls == [] and e2e.rec.a2a_rpc_posts() == []
        )  # nothing ran before the answer
        approval = interrupt.get("approval") or interrupt
        actions = approval["actions"]
        assert [a["name"] for a in actions] == [TOOL]
        assert actions[0]["args"] == {"message": "needs approval", "files": []}
        approval_id = approval.get("id") or approval.get("approval_id")
        action_id = actions[0]["action_id"]

        decided: list[dict] = []
        with e2e.tc.stream(
            "POST",
            f"/internal/approvals/{approval_id}/decisions/stream",
            json={"decisions": [{"action_id": action_id, "type": "approve"}]},
            headers=e2e.headers,
        ) as resp:
            assert resp.status_code == 200, resp.read()
            for line in resp.iter_lines():
                if line.startswith("data:") and line[5:].strip():
                    decided.append(json.loads(line[5:].strip()))

        assert "REMOTE-SAYS needs approval" in _done(decided)["response"]
        assert [c["message"] for c in e2e.rec.remote_calls] == ["needs approval"]

    def test_a_rejection_never_reaches_the_remote(self, e2e):
        local = e2e.make_agent("local", has_memory=True)
        e2e.make_connection(link_to=[local])
        e2e.add_hitl(local, [TOOL])
        e2e.fake_llm(TOOL, message="needs approval")
        e2e.script_remote(echo_script())
        events = e2e.chat_stream(local)
        approval = next(e for e in events if e["type"] == "hitl_interrupt")["data"]
        approval = approval.get("approval") or approval

        resp = e2e.tc.post(
            f"/internal/approvals/{approval.get('id') or approval.get('approval_id')}/cancel",
            headers=e2e.headers,
        )

        assert resp.status_code == 200, resp.text
        assert e2e.rec.remote_calls == [] and e2e.rec.a2a_rpc_posts() == []

    def test_the_mcp_channel_rejects_the_pause_without_calling_the_remote(self, e2e):
        local = e2e.make_agent("local", has_memory=True)
        e2e.make_connection(link_to=[local])
        e2e.add_hitl(local, [TOOL])
        e2e.fake_llm(TOOL, message="needs approval")
        e2e.script_remote(echo_script())

        async def run() -> list:
            with SessionLocal() as db:
                service = AgentStreamingService(db)
                return [
                    ev
                    async for ev in service.stream_agent_events(
                        local,
                        "go",
                        user_context={"api_key": e2e.remote_key, "app_id": e2e.app_id},
                        db=db,
                        channel=ApprovalChannel.MCP,
                    )
                ]

        events = e2e.tc.portal.call(run)

        names = [ev.type for ev in events]
        assert "hitl_interrupt" not in names
        assert "error" in names  # the pause is rejected on the spot, never approved
        assert e2e.rec.remote_calls == [] and e2e.rec.a2a_rpc_posts() == []


# --------------------------------------------------------------------------- (e) kill switch


class TestKillSwitch:
    def test_disabled_client_offers_no_tool_and_makes_no_request(
        self, e2e, monkeypatch, caplog
    ):
        local = e2e.make_agent("local", has_memory=True)
        e2e.make_connection(link_to=[local])
        monkeypatch.setenv("A2A_CLIENT_ENABLED", "false")
        clear_caches()
        e2e.fake_llm(TOOL, message="hello")
        e2e.script_remote(echo_script())

        # The platform loggers do not propagate to the root: attach the capture handler to the one that warns.
        from services.a2a_client import tool_factory

        tool_factory.logger.addHandler(caplog.handler)
        caplog.set_level(logging.WARNING)
        try:
            resp = e2e.chat(local)
        finally:
            tool_factory.logger.removeHandler(caplog.handler)

        assert resp.status_code == 200, resp.text
        assert "NO-TOOL" in resp.json()["response"]
        assert all(TOOL not in names for names in e2e.rec.llm_bound)
        assert [r for r in e2e.rec.a2a_requests if r["path"].startswith("/a2a")] == []
        assert e2e.rec.remote_calls == []
        warnings = [
            r
            for r in caplog.records
            if "client_disabled" in r.getMessage() and r.levelno == logging.WARNING
        ]
        assert len(warnings) == 1  # once per turn per connection


# --------------------------------------------------------------------------- (f) hop loop


class TestHopLoop:
    def test_a_connection_to_the_agents_own_endpoint_stops_at_the_hop_limit(
        self, e2e, monkeypatch
    ):
        monkeypatch.setenv("A2A_CLIENT_MAX_HOPS", "2")
        clear_caches()
        looper = e2e.make_agent(
            "looper", has_memory=False, a2a_enabled=True, a2a_card_visibility="public"
        )
        e2e.make_connection("Self", target_agent_id=looper, link_to=[looper])
        e2e.fake_llm(
            "a2a_Self", message="again"
        )  # remote_script stays None: the real agent answers

        resp = e2e.chat(looper)

        assert resp.status_code == 200, resp.text
        answer = resp.json()["response"]
        assert "maximum agent delegation depth" in answer
        # Hop 1 and 2 are served; the third delegation is refused before any network call.
        assert _a2a_hops(e2e) == [1.0, 2.0]
        assert len(e2e.rec.a2a_rpc_posts()) == 2


# --------------------------------------------------------------------------- (g) deleted connection


class TestConnectionDeletedMidLife:
    def test_the_agent_keeps_running_without_the_tool_and_keeps_the_file(self, e2e):
        local = e2e.make_agent("local", has_memory=True)
        conn = e2e.make_connection(link_to=[local])
        e2e.fake_llm(TOOL, message="make a report")
        e2e.script_remote(_file_script(e2e, "report.txt", b"remote produced"))
        first = e2e.chat(local, "go")
        assert first.status_code == 200, first.text
        cid = first.json()["conversation_id"]
        assert _context_rows(conn)

        e2e.delete_connection(conn)
        e2e.rec.llm_bound.clear()
        second = e2e.chat(local, "again", conversation_id=cid)

        assert second.status_code == 200, second.text
        assert "NO-TOOL" in second.json()["response"]
        assert (
            all(TOOL not in names for names in e2e.rec.llm_bound) and e2e.rec.llm_bound
        )
        assert len(e2e.rec.a2a_rpc_posts()) == 1  # nothing new after the delete
        assert (
            _context_rows(conn) == []
        )  # the context went with the connection (FK cascade)
        files = e2e.tc.get(
            f"/internal/apps/{e2e.app_id}/agents/{local}/files?conversation_id={cid}",
            headers=e2e.headers,
        )
        assert [f["filename"] for f in files.json()["files"]] == [
            "report.txt"
        ]  # the received file stays


# --------------------------------------------------------------------------- (h) verification columns


class TestVerificationColumnsUntouched:
    def test_executions_never_write_the_last_verification_columns(self, e2e):
        local = e2e.make_agent("local", has_memory=True)
        conn = e2e.make_connection(link_to=[local])
        before = e2e.connection_row(conn)
        e2e.fake_llm(TOOL, message="one")
        e2e.script_remote(echo_script())
        cid = e2e.chat(local).json()["conversation_id"]
        e2e.fake_llm(TOOL, message="two")
        e2e.chat(local, conversation_id=cid)
        # A failing call (the remote answers a failed task) must not touch them either.

        async def failing(entry, kwargs):
            from tools.streaming_utils import AgentStreamEvent

            yield AgentStreamEvent("error", {"message": "boom"})

        e2e.script_remote(failing)
        e2e.fake_llm(TOOL, message="three")
        e2e.chat(local, conversation_id=cid)

        assert len(e2e.rec.a2a_rpc_posts()) == 3
        assert e2e.connection_row(conn) == before
