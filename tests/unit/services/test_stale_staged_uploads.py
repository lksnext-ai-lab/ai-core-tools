"""The clean-up worker removes the temporary upload files that a killed process left in repository storage."""

import os
import time

import pytest
from repositories.folder_repository import FolderRepository
from services import file_cleanup_worker
from utils.repository_files import STAGING_DIRECTORY_NAME, staging_directory

from tests import _repository_storage as storage
from tests._repository_storage import snapshot

repos = storage.repos  # the guarded fixture

STAGED = f".upload-{'0af3' * 8}.tmp"
TWO_DAYS = 2 * 86400
HEX = "0af3" * 8


@pytest.fixture
def folders(mocker):
    """The folder names the database has: none unless the test adds them to the returned set."""
    names = set()
    mocker.patch.object(FolderRepository, "get_existing_names", side_effect=lambda _db, asked: names & set(asked))
    return names


def put(directory, name, age_seconds):
    path = directory / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x")
    when = time.time() - age_seconds
    os.utime(path, (when, when))


def test_only_old_temporary_upload_files_are_removed(repos, mocker, tmp_path):
    for name in (STAGED, f"docs/deep/{STAGED}"):
        put(repos.own, name, TWO_DAYS)
    kept = (f"docs/.upload-{'1' * 32}.tmp", ".upload-notes.tmp", "old.pdf", f"report{STAGED}")
    for name in kept:
        put(repos.own, name, 60 if name.startswith("docs/") else TWO_DAYS)
    before = snapshot(repos)
    mocker.patch.object(file_cleanup_worker, "_config", return_value={
        "TMP_CLEANUP_ENABLED": True, "TMP_BASE_FOLDER": str(repos.scratch),
        "TMP_EPHEMERAL_ORPHAN_HOURS": 1, "TMP_PERSISTENT_TTL_DAYS": 7,
    })
    mocker.patch.object(file_cleanup_worker, "_protected_output_paths", return_value=set())
    mocker.patch.object(file_cleanup_worker, "sweep_orphan_chat_temp_repositories")

    file_cleanup_worker._run_one_sweep_sync()

    removed = set(before) - set(snapshot(repos))
    assert removed == {f"{repos.own_id}/{STAGED}", f"{repos.own_id}/docs/deep/{STAGED}"}


def test_the_date_of_another_file_is_not_read(repos, mocker):
    put(repos.own, STAGED, TWO_DAYS)
    put(repos.own, "old.pdf", TWO_DAYS)
    getmtime = mocker.spy(file_cleanup_worker.os.path, "getmtime")

    file_cleanup_worker._remove_stale_staged_uploads(str(repos.base))

    assert [os.path.basename(call.args[0]) for call in getmtime.call_args_list] == [STAGED]


def age(path, seconds=TWO_DAYS):
    when = time.time() - seconds
    os.utime(path, (when, when), follow_symlinks=False)


def staging(repos, directory, *names, file_age=TWO_DAYS):
    path = repos.own / directory
    path.mkdir(parents=True, exist_ok=True)
    for name in names:
        put(path, name, file_age)
    age(path)
    return path


def test_old_staging_directories_of_media_tasks_are_removed(repos, folders):
    staging(repos, f".download-{HEX}", "7.mp4.part", "7.f140.m4a")
    staging(repos, f"docs/.audio-{HEX}", "talk_audio.wav")
    staging(repos, f".download-{'1' * 32}")
    before = snapshot(repos)

    removed = file_cleanup_worker._remove_stale_media_directories(str(repos.base))

    assert removed == 3
    assert {path for path in set(before) - set(snapshot(repos)) if "." in path.rsplit("/", 1)[-1]} >= {
        f"{repos.own_id}/.download-{HEX}/7.mp4.part", f"{repos.own_id}/docs/.audio-{HEX}/talk_audio.wav"
    }
    assert not list(repos.own.rglob(".download-*")) and not list(repos.own.rglob(".audio-*"))


def test_staging_directories_in_use_or_with_other_content_are_kept(repos, folders):
    staging(repos, f".download-{'2' * 32}", "7.mp4", file_age=60)
    written = staging(repos, f".audio-{'3' * 32}", "talk_audio.wav")
    os.utime(written)  # just written to
    staging(repos, f".audio-{'4' * 32}", "contract.pdf")
    staging(repos, f".download-{'5' * 32}", "notes.txt")
    nested = staging(repos, f".download-{'6' * 32}", "7.mp4")
    (nested / "8.sub").mkdir()
    age(nested)
    before = snapshot(repos)

    assert file_cleanup_worker._remove_stale_media_directories(str(repos.base)) == 0
    assert snapshot(repos) == before


def test_a_folder_with_an_ordinary_name_is_not_taken_for_a_staging_directory(repos, folders):
    staging(repos, ".download-invoices", "2024.pdf")
    staging(repos, ".audio-original", "talk_audio.wav")
    staging(repos, ".download-abcd1234", "7.mp4")
    staging(repos, f"download-{HEX}", "7.mp4")
    staging(repos, f".download-{HEX}0", "7.mp4")
    before = snapshot(repos)

    assert file_cleanup_worker._remove_stale_media_directories(str(repos.base)) == 0
    assert snapshot(repos) == before


def test_a_directory_named_as_a_folder_of_a_repository_is_kept(repos, folders):
    folders.add(f".download-{HEX}")
    staging(repos, f".download-{HEX}", "2024.pdf")
    before = snapshot(repos)

    assert file_cleanup_worker._remove_stale_media_directories(str(repos.base)) == 0
    assert snapshot(repos) == before


def test_nothing_is_removed_when_the_folders_cannot_be_read(repos, mocker):
    mocker.patch.object(FolderRepository, "get_existing_names", side_effect=RuntimeError("database down"))
    staging(repos, f".download-{HEX}", "7.mp4")
    before = snapshot(repos)

    assert file_cleanup_worker._remove_stale_media_directories(str(repos.base)) == 0
    assert snapshot(repos) == before


def test_the_staging_sweep_follows_no_symlink(repos, folders):
    target = staging(repos, "kept", "7.mp4")
    (repos.own / f".download-{'7' * 32}").symlink_to(target, target_is_directory=True)
    linked_file = staging(repos, f".download-{'8' * 32}")
    (linked_file / "9.mp4").symlink_to(target / "7.mp4")
    age(linked_file / "9.mp4")
    age(linked_file)

    assert file_cleanup_worker._remove_stale_media_directories(str(repos.base)) == 0
    assert (target / "7.mp4").is_file() and (linked_file / "9.mp4").is_symlink()


@pytest.mark.parametrize("kind", ["download", "audio"])
def test_the_clean_up_recognises_the_directories_media_tasks_make(repos, kind):
    with staging_directory(str(repos.own), kind) as path:
        assert STAGING_DIRECTORY_NAME.fullmatch(os.path.basename(path))["kind"] == kind
        put(repos.own / os.path.basename(path), "7.mp4", 0)
    assert not os.path.exists(path)
