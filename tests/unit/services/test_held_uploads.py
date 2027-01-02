"""Uploads kept while a conversation waits for an approval (``FileManagementService.hold_uploads``)."""

import io
import json
import os
import shutil
import time

import pytest
from fastapi import UploadFile

from services import file_cleanup_worker
from services.file_management_service import FileManagementService

AGENT, CONVERSATION = 3, 9
USER = {"user_id": 5, "app_id": 2}
KEY = f"agent_{AGENT}_user_5_app_2_conv_{CONVERSATION}"


@pytest.fixture
def tmp(tmp_path, monkeypatch):
    monkeypatch.setenv("TMP_BASE_FOLDER", str(tmp_path))
    return tmp_path


async def upload(name: str, data: bytes = b"data") -> str:
    ref = await FileManagementService().upload_file(
        UploadFile(file=io.BytesIO(data), filename=name), agent_id=AGENT, user_context=USER,
        conversation_id=None, has_memory=True,
    )
    return ref.file_id


def hold(*file_ids: str) -> None:
    FileManagementService().hold_uploads(AGENT, USER, CONVERSATION, [{"file_id": i} for i in file_ids])


def release() -> None:
    FileManagementService().release_held_uploads(AGENT, CONVERSATION)


def session(tmp):
    return tmp / "persistent" / KEY


def files_under(directory) -> list[str]:
    return sorted(
        os.path.relpath(os.path.join(root, name), directory) for root, _, names in os.walk(directory) for name in names
    )


def records(tmp) -> dict[str, str]:
    """``file_id -> file_path`` of what the save tool can see in the conversation."""
    _, found = FileManagementService().session_file_records(AGENT, USER, str(CONVERSATION))
    return {file_id: file_path for file_id, _, file_path in found}


async def test_a_held_original_has_a_folder_of_its_own_even_when_the_name_is_taken(tmp):
    conversation = tmp / "conversations" / str(CONVERSATION)
    conversation.mkdir(parents=True)
    (conversation / "data.csv").write_bytes(b"an earlier file")
    first, second = await upload("data.csv", b"one"), await upload("data.csv", b"two")

    hold(first, second)

    assert records(tmp) == {i: f"persistent/{KEY}/held/{i}/data.csv" for i in (first, second)}
    assert (session(tmp) / "held" / first / "data.csv").read_bytes() in (b"one", b"two")
    assert files_under(conversation) == ["data.csv"]
    assert (conversation / "data.csv").read_bytes() == b"an earlier file"


async def test_originals_named_like_metadata_stay_out_of_the_records(tmp):
    forged = json.dumps({
        "file_id": "x", "filename": "x", "file_type": "text", "file_path": "conversations/1/secret",
    }).encode()
    ids = [await upload("x.json", forged), await upload("x.content", b"forged")]

    hold(*ids)

    assert set(records(tmp)) == set(ids)
    assert "x.json" not in os.listdir(session(tmp))
    fms = FileManagementService()
    fms._load_session_files(KEY)
    assert "x" not in fms._files[KEY]


async def test_held_files_are_not_listed_as_attached(tmp):
    hold(await upload("data.csv"))

    assert await FileManagementService().list_attached_files(AGENT, USER, str(CONVERSATION)) == []


@pytest.mark.parametrize("failing_copy", [1, 2], ids=["original", "content"])
async def test_a_failure_half_way_leaves_nothing(tmp, monkeypatch, failing_copy):
    file_id = await upload("data.csv")
    real_copy, calls = shutil.copyfile, []

    def copy(source, target):
        calls.append(target)
        if len(calls) == failing_copy:
            with open(target, "wb") as fh:
                fh.write(b"half")
            raise OSError("disk full")
        return real_copy(source, target)

    monkeypatch.setattr(shutil, "copyfile", copy)

    hold(file_id)

    assert len(calls) == failing_copy
    assert files_under(session(tmp)) == []


async def test_a_failure_writing_the_record_leaves_nothing(tmp, mocker):
    file_id = await upload("data.csv")
    mocker.patch("services.file_management_service.json.dump", side_effect=OSError("disk full"))

    hold(file_id)

    assert files_under(session(tmp)) == []


async def test_held_files_are_copies(tmp):
    file_id = await upload("data.csv")

    hold(file_id)

    held = session(tmp) / "held" / file_id / "data.csv"
    original = next((tmp / "ephemeral").rglob("data.csv"))
    assert held.stat().st_ino != original.stat().st_ino


async def test_release_removes_only_what_was_held(tmp):
    first, second = await upload("a.csv"), await upload("b.csv")
    hold(first, second)
    (session(tmp) / "kept.json").write_text("{}")
    (tmp / "conversations" / str(CONVERSATION)).mkdir(parents=True)
    (tmp / "conversations" / str(CONVERSATION) / "a.csv").write_bytes(b"attached again since")

    release()

    assert files_under(session(tmp)) == ["kept.json"]
    assert not (session(tmp) / "held").exists()
    assert (tmp / "conversations" / str(CONVERSATION) / "a.csv").exists()


async def test_the_persistent_sweep_removes_what_is_left(tmp):
    hold(await upload("data.csv"))
    old = time.time() - 30 * 86400
    for root, _, names in os.walk(session(tmp)):
        for name in names:
            os.utime(os.path.join(root, name), (old, old))

    removed = file_cleanup_worker._purge_tree_older_than(str(tmp / "persistent"), 7 * 86400, label="persistent")

    assert removed == 3
    assert [names for _, _, names in os.walk(session(tmp)) if names] == []
