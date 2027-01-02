"""Media uploads never overwrite a file, and the extracted audio follows the media file's final name.

On the guarded ``repos`` fixture (see ``tests/_repository_storage.py``).
"""

import os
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


def _fake_audio(mocker):
    """An extraction that writes b"wav" wherever it is told to."""
    segment = mocker.patch.object(media_tasks, "AudioSegment")
    audio = segment.from_file.return_value.set_channels.return_value.set_frame_rate.return_value

    def export(path, format):
        with open(path, "wb") as output:
            output.write(b"wav")

    audio.export.side_effect = export


def test_extracted_audio_is_named_after_the_media_file(mocker, repos):
    _fake_audio(mocker)

    path = media_tasks._extract_audio(str(repos.own / "5-2.mp4"), str(repos.own))

    assert path == str(repos.own / "5-2_audio.wav")
    assert (repos.own / "5-2_audio.wav").read_bytes() == b"wav"


def test_extracted_audio_never_replaces_a_file(mocker, repos):
    _fake_audio(mocker)
    (repos.own / "5_audio.wav").write_bytes(b"somebody else's")

    path = media_tasks._extract_audio(str(repos.own / "5.mp4"), str(repos.own))

    assert path == str(repos.own / "5_audio-2.wav")
    assert (repos.own / "5_audio.wav").read_bytes() == b"somebody else's"
    assert not list(repos.own.glob(".audio-*"))


def _fake_youtube(mocker, *, extension="mp4", error=None):
    """A yt-dlp that writes where its output template says, unless a file is already there (as the real one)."""

    def youtube_dl(options):
        target = options["outtmpl"].replace("%(ext)s", extension)

        def extract_info(_url, download):
            if error:
                with open(f"{target}.part", "wb") as output:
                    output.write(b"half")
                raise error
            if not os.path.exists(target):
                with open(target, "wb") as output:
                    output.write(b"downloaded")
            return {}

        ydl = MagicMock()
        ydl.__enter__.return_value = ydl
        ydl.extract_info.side_effect = extract_info
        ydl.prepare_filename.return_value = target
        return ydl

    mocker.patch.object(media_tasks.yt_dlp, "YoutubeDL", side_effect=youtube_dl)


@pytest.mark.parametrize("existing", ["5.mp4", "5_audio.wav"])
def test_a_youtube_download_never_adopts_or_replaces_a_file(mocker, repos, existing):
    _fake_youtube(mocker)
    (repos.own / existing).write_bytes(b"somebody else's")

    path = media_tasks._download_youtube("https://youtu.be/x", 5, str(repos.own))

    assert path == str(repos.own / "5-2.mp4")
    assert (repos.own / "5-2.mp4").read_bytes() == b"downloaded"
    assert (repos.own / existing).read_bytes() == b"somebody else's"
    assert not list(repos.own.glob(".download-*"))


def test_a_failed_youtube_download_leaves_nothing(mocker, repos):
    _fake_youtube(mocker, error=RuntimeError("HTTP Error 403"))
    before = snapshot(repos, folders=True)

    with pytest.raises(ValueError, match="blocking downloads"):
        media_tasks._download_youtube("https://youtu.be/x", 5, str(repos.own))

    assert snapshot(repos, folders=True) == before
