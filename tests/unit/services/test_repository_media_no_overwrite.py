"""Media uploads never overwrite a file, and the extracted audio follows the media file's final name.

On the guarded ``repos`` fixture (see ``tests/_repository_storage.py``).
"""

from unittest.mock import AsyncMock, MagicMock

import pytest
from services.media_service import MediaService
from sqlalchemy.exc import IntegrityError
from tasks import media_tasks

from tests import _repository_storage as storage
from tests._repository_storage import snapshot

repos = storage.repos  # the guarded fixture


class _UniqueViolation(Exception):
    pgcode = "23505"


def session():
    """A mock session whose flush numbers the new media 5."""
    db = MagicMock()
    db.flush.side_effect = lambda: setattr(db.add.call_args.args[0], "media_id", 5)
    return db


async def upload_media(db, name="clip.mp4", content=b"video"):
    file = MagicMock(filename=name)
    file.read = AsyncMock(return_value=content)
    return await MediaService._create_upload(file, db, MagicMock(), silo_id=7, repository_id=1, folder_id=None)


async def test_the_media_name_is_kept_when_free(repos):
    media = await upload_media(session())

    assert media.file_path == str(repos.own / "5.mp4")
    assert (repos.own / "5.mp4").read_bytes() == b"video"


@pytest.mark.parametrize("existing", ["5.mp4", "5_audio.wav"])
async def test_an_existing_file_is_not_overwritten(repos, existing):
    (repos.own / existing).write_bytes(b"somebody else's")

    media = await upload_media(session())

    assert media.file_path == str(repos.own / "5-2.mp4")
    assert (repos.own / "5-2.mp4").read_bytes() == b"video"
    assert (repos.own / existing).read_bytes() == b"somebody else's"


async def test_a_failed_commit_removes_only_the_new_file(repos):
    (repos.own / "5.mp4").write_bytes(b"somebody else's")
    before = snapshot(repos, folders=True)
    db = session()
    db.commit.side_effect = IntegrityError("COMMIT", {}, _UniqueViolation("duplicate key"))

    with pytest.raises(IntegrityError):
        await upload_media(db)

    assert snapshot(repos, folders=True) == before
    db.rollback.assert_called()


async def test_the_bytes_are_read_before_the_repository_is_locked(repos):
    events = []
    db = session()
    db.execute.side_effect = lambda *_args: events.append("lock")
    file = MagicMock(filename="clip.mp4")
    file.read = AsyncMock(side_effect=lambda: events.append("read") or b"video")

    await MediaService._create_upload(file, db, MagicMock(), silo_id=7, repository_id=1, folder_id=None)

    assert events[0] == "read"
    assert "lock" in events


def test_extracted_audio_is_named_after_the_media_file(mocker, repos):
    segment = mocker.patch.object(media_tasks, "AudioSegment")
    audio = segment.from_file.return_value.set_channels.return_value.set_frame_rate.return_value

    path = media_tasks._extract_audio(str(repos.own / "5-2.mp4"), str(repos.own))

    assert path == str(repos.own / "5-2_audio.wav")
    audio.export.assert_called_once_with(path, format="wav")
