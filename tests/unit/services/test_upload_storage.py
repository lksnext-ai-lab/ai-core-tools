"""Where uploads and their records are stored, and which stored paths are used."""

import io
import json
import os
from unittest.mock import MagicMock, patch

import pytest
from fastapi import UploadFile

from services.agent_execution_service import _attached_file_path, _LazySandboxHandle
from services.file_management_service import FileManagementService
from tools.agentTools import build_human_message
from tools.sandbox.provider import SandboxHandle
from utils.path_safety import UnsafePathError

AGENT, USER = 3, {"user_id": 5, "app_id": 7}
KEY = "agent_3_user_5_app_7"


@pytest.fixture
def base(tmp_path):
    folder = tmp_path / "tmp"
    with patch("utils.config.get_app_config", return_value={"TMP_BASE_FOLDER": str(folder)}):
        yield folder


@pytest.fixture
def other_files(base):
    """Two files that are not of the session."""
    inside, outside = base / "conversations" / "99" / "theirs.txt", base.parent / "repository.pdf"
    for path in (inside, outside):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("keep")
    return inside, outside


async def turn(*files, memory=False, conversation=None):
    """The files of one chat request, from a new service instance as in every request."""
    service = FileManagementService()
    refs = await service.resolve_chat_files(
        [UploadFile(io.BytesIO(body), filename=name) for name, body in files], None, AGENT, dict(USER),
        conversation, has_memory=memory,
    )
    return service, refs


def write_record(base, name, *, key=KEY, area="ephemeral", **fields):
    folder = base / area / key
    folder.mkdir(parents=True, exist_ok=True)
    record = {"file_id": name, "filename": "a.txt", "file_type": "text"} | fields
    (folder / f"{name}.json").write_text(json.dumps(record))
    (folder / f"{name}.content").write_text("text")


def files_under(folder):
    return [p for p in folder.rglob("*") if p.is_file()]


async def test_uploads_are_listed_as_they_were_sent(base, other_files):
    for path in other_files:
        relative = os.path.relpath(path, base)
        record = json.dumps({"file_id": "x", "filename": "a.txt", "file_type": "text", "file_path": relative})
        service, refs = await turn(("x.json", record.encode()), ("x.content", b"text"))

        assert sorted(ref.filename for ref in refs) == ["x.content", "x.json"]
        listed = (await turn())[1]
        assert sorted(ref.filename for ref in listed) == ["x.content", "x.json"]

        await service.cleanup_ephemeral_refs(refs)
        assert path.read_text() == "keep"
    assert files_under(base / "ephemeral") == [] and os.listdir(base / "ephemeral") == []


async def test_uploads_of_one_name_keep_their_own_content(base):
    _, refs = await turn(("a.txt", b"one"), ("a.txt", b"two"))

    assert [(base / ref.file_path).read_bytes() for ref in refs] == [b"one", b"two"]


async def test_only_paths_of_the_session_are_used(base, other_files):
    for index, path in enumerate(other_files):
        write_record(base, f"relative{index}", file_path=os.path.relpath(path, base))
        write_record(base, f"absolute{index}", file_path=str(path))
    write_record(base, "renamed", file_id="../../other")

    service, refs = await turn()
    await service.cleanup_ephemeral_refs(refs)

    assert refs == []
    assert [path.read_text() for path in other_files] == ["keep", "keep"]


@pytest.mark.parametrize("fields", [{"file_path": "conversations/99/theirs.txt"}, {"filename": "theirs.txt"}])
async def test_an_ephemeral_record_uses_only_its_own_folder(base, other_files, fields):
    key = f"{KEY}_conv_99"
    write_record(base, "f1", key=key, **fields)

    listed = await FileManagementService().list_attached_files(AGENT, dict(USER), "99")

    assert [f["file_path"] for f in listed if f["file_path"]] == []


@pytest.mark.parametrize("key", ["", ".", "..", "a/b", "a/../b", "/tmp", "a\0b"])
def test_a_session_key_names_one_directory(base, key):
    with pytest.raises(UnsafePathError):
        FileManagementService._child_dir(str(base), key)


async def test_uploads_work_when_the_temporary_folder_is_a_link(tmp_path):
    (tmp_path / "deep" / "er" / "tmp").mkdir(parents=True)
    (tmp_path / "link").symlink_to(tmp_path / "deep" / "er" / "tmp")
    with patch("utils.config.get_app_config", return_value={"TMP_BASE_FOLDER": str(tmp_path / "link")}):
        await turn(("a.txt", b"one"))
        _, refs = await turn()

    assert [ref.filename for ref in refs] == ["a.txt"]


async def test_clean_up_removes_nothing_outside_the_session(base, other_files):
    service, (ref,) = await turn(("a.txt", b"one"))
    for path in other_files:
        ref.file_path = os.path.relpath(path, base)
        await service.cleanup_ephemeral_refs([ref])

    assert [path.read_text() for path in other_files] == ["keep", "keep"]


async def test_removing_a_file_of_a_conversation_leaves_the_others(base, other_files):
    key = f"{KEY}_conv_12"
    write_record(base, "f1", key=key, area="persistent", file_path="conversations/99/theirs.txt")

    await FileManagementService()._remove_file_from_disk(key, "f1")

    assert other_files[0].read_text() == "keep"
    assert files_under(base / "persistent") == []


async def test_a_conversation_keeps_its_uploads_and_outputs(base):
    _, (upload,) = await turn(("a.txt", b"one"), memory=True, conversation=12)
    output = base / "conversations" / "12" / "output"
    output.mkdir()
    (output / "made.csv").write_text("a,b")
    await FileManagementService().sync_output_files(str(output), AGENT, dict(USER), "12")

    _, refs = await turn(memory=True, conversation=12)

    assert upload.file_path == "conversations/12/a.txt"
    assert sorted(ref.file_path for ref in refs) == ["conversations/12/a.txt", "conversations/12/output/made.csv"]


@pytest.mark.parametrize("context, conversation, workspace", [
    (USER, None, KEY),
    (USER | {"conversation_id": "12"}, None, KEY),
    (None, None, "agent_3_user_anonymous_app_default"),
])
async def test_outputs_without_a_conversation_are_found(base, context, conversation, workspace):
    output = base / "persistent" / workspace / "output"
    output.mkdir(parents=True)
    (output / "made.csv").write_text("a,b")
    await FileManagementService().sync_output_files(str(output), AGENT, context, conversation)

    listed = await FileManagementService().list_attached_files(AGENT, context, conversation)

    assert [f["filename"] for f in listed] == ["made.csv"]


async def test_files_stored_before_the_upgrade_are_still_found_and_removed(base):
    write_record(base, "old", file_path=f"ephemeral/{KEY}/a.txt")
    (base / "ephemeral" / KEY / "a.txt").write_text("text")

    service, refs = await turn()
    assert [ref.file_id for ref in refs] == ["old"]
    await service.cleanup_ephemeral_refs(refs)

    assert files_under(base) == []


def test_a_path_outside_the_temporary_folder_is_not_used(base, other_files):
    inside, outside = other_files
    assert _attached_file_path(str(base), "conversations/99/theirs.txt") == str(inside)
    assert _attached_file_path(str(base), "../repository.pdf") is None
    assert _attached_file_path(str(base), str(outside)) is None


def test_the_sandbox_gets_the_text_when_the_path_is_outside(base, other_files):
    provider = MagicMock(requires_file_sync=True, PROVIDER_NAME="opensandbox")
    provider.list_files.return_value = []
    lazy = _LazySandboxHandle(
        session_key="k", provider=provider, working_dir=str(base), tmp_base=str(base),
        processed_files=[{"filename": "a.txt", "file_path": "../repository.pdf", "content": "mine"}],
    )
    sessions = MagicMock()
    sessions.get_or_create.return_value = SandboxHandle(
        sandbox_id="s", working_dir=str(base), provider_name="opensandbox", metadata={}
    )

    with patch("services.sandbox_session_service.sandbox_session_service", sessions):
        lazy.get()

    assert provider.write_file.call_args.args[2] == b"mine"


@pytest.mark.parametrize("public_url", ["", "https://example.com"])
def test_an_image_outside_the_temporary_folder_is_not_sent(base, other_files, monkeypatch, public_url):
    monkeypatch.setenv("AICT_BASE_URL", public_url)
    with patch("tools.agentTools.get_app_config", return_value={"TMP_BASE_FOLDER": str(base)}):
        message = build_human_message(MagicMock(prompt_template=None), "hello", [{"file_path": "../repository.pdf", "file_id": "f"}], USER)

    assert [part["type"] for part in message.content] == ["text"]
