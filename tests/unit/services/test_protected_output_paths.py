"""Which stored files the clean-up worker keeps because a notification still needs them."""
import json
import os

import pytest

from services import file_cleanup_worker

FILE_ID = "11111111-2222-3333-4444-555555555555"


@pytest.fixture
def session(tmp_path, mocker):
    """The folder of one session, with the record of a file that a pending notification needs."""
    query = mocker.patch("db.database.SessionLocal").return_value.__enter__.return_value.query.return_value
    query.filter.return_value.all.return_value = [([{"file_id": FILE_ID}],)]
    directory = tmp_path / "persistent" / "agent_1_user_2_app_3"
    (directory / "output").mkdir(parents=True)
    (directory / "output" / "report.pdf").write_bytes(b"report")
    (directory / f"{FILE_ID}.json").write_text(
        json.dumps({"file_id": FILE_ID, "file_path": "persistent/agent_1_user_2_app_3/output/report.pdf"})
    )
    return directory


def protected(session):
    found = file_cleanup_worker._protected_output_paths(str(session.parent.parent))
    return {os.path.relpath(path, os.path.realpath(session)) for path in found}


def test_the_record_and_its_file_are_kept(session):
    assert protected(session) == {f"{FILE_ID}.json", f"{FILE_ID}.content", "output/report.pdf"}


@pytest.mark.parametrize("folder", ["input", "output", "files/other-id", "held/other-id"])
def test_a_users_file_named_like_a_record_is_not_read(session, folder):
    (session / folder).mkdir(parents=True, exist_ok=True)
    (session / folder / f"{FILE_ID}.json").write_text("not a record")

    assert protected(session) == {f"{FILE_ID}.json", f"{FILE_ID}.content", "output/report.pdf"}
