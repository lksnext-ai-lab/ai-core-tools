"""The clean-up worker removes the temporary upload files that a killed process left in repository storage."""

import os
import time

from services import file_cleanup_worker

from tests import _repository_storage as storage
from tests._repository_storage import snapshot

repos = storage.repos  # the guarded fixture

STAGED = f".upload-{'0af3' * 8}.tmp"
TWO_DAYS = 2 * 86400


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
