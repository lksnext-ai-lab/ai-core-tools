"""AC-6 to AC-9 of agent-multi-silo-file-save: uploads, clean-up, deletion and moves never touch another file.

Real rows, on the guarded fixtures of ``tests/_repository_storage.py``. The vector store is mocked. The tests
that commit fixture rows (``db.commit()``) do so because a failed operation rolls its transaction back.
"""

import asyncio
import os
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from db.database import SessionLocal
from fastapi import HTTPException
from models.app_collaborator import AppCollaborator, CollaborationRole
from models.folder import Folder
from models.media import Media
from models.repository import Repository
from models.resource import Resource
from models.silo import Silo
from repositories.resource_repository import ResourceRepository
from services import silo_service
from services.folder_service import FolderService
from services.media_service import MediaService
from services.resource_service import UNSAFE_FILE_MSG, ResourceService
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError, OperationalError, PendingRollbackError

from tests import _repository_storage as storage
from tests._repository_storage import snapshot, upload
from tests.factories import AppFactory, SiloFactory, configure_factories

db_repos = storage.db_repos  # the guarded fixture

APIS = ["internal", "public"]


@pytest.fixture(autouse=True)
def vectors(mocker):
    """No embedding or vector store calls."""
    methods = ("index_resource", "delete_resource", "update_resource_metadata", "update_media_metadata")
    return {name: mocker.patch.object(silo_service.SiloService, name) for name in methods}


@pytest.fixture
def api(owner_headers, fake_api_key):
    """``name -> (headers, url of the repository's documents)``."""

    def internal(repos):
        return f"/internal/apps/{repos.app.app_id}/repositories/{repos.repository.repository_id}/resources"

    def public(repos):
        return f"/public/v1/app/{repos.app.app_id}/resources/{repos.repository.repository_id}"

    return {"internal": (owner_headers, internal), "public": ({"X-API-KEY": fake_api_key.key}, public)}


def upload_files(client, api, api_name, repos, files, folder=None):
    headers, url = api[api_name]
    response = client.post(
        url(repos),
        files=[("files", (name, content, "text/plain")) for name, content in files],
        data={"folder_id": str(folder.folder_id)} if folder else {},
        headers=headers,
    )
    assert response.status_code in (200, 201), response.text
    return response.json()


def content_of(client, api, repos, resource_id):
    headers, url = api["internal"]
    response = client.get(f"{url(repos)}/{resource_id}/download", headers=headers)
    assert response.status_code == 200, response.text
    return response.content


class _UniqueViolation(Exception):
    pgcode = "23505"


def refusal():
    """A commit the server definitely did not apply."""
    return IntegrityError("COMMIT", {}, _UniqueViolation("duplicate key"))


def lose_the_reply_of_the_commit(mocker, db):
    """The server commits, then the connection drops before its answer arrives."""
    commit = db.commit

    def commit_and_fail():
        commit()
        raise OperationalError("COMMIT", {}, Exception("server closed the connection unexpectedly"))

    return mocker.patch.object(db, "commit", side_effect=commit_and_fail)


def move(repos, resource_id, folder):
    return ResourceService.move_resource_to_folder(
        resource_id, repos.repository.repository_id, folder.folder_id if folder else None, repos.db
    )


class TestUpload:
    @pytest.mark.parametrize("api_name", APIS)
    def test_same_name_twice(self, client, db_repos, api, api_name):
        first = upload_files(client, api, api_name, db_repos, [("report.txt", b"one")])
        second = upload_files(client, api, api_name, db_repos, [("report.txt", b"two")])

        created = [*first["created_resources"], *second["created_resources"]]
        assert [r["uri"] for r in created] == ["report.txt", "report-2.txt"]
        assert [content_of(client, api, db_repos, r["resource_id"]) for r in created] == [b"one", b"two"]

    @pytest.mark.parametrize("api_name", APIS)
    def test_same_name_twice_in_one_request(self, client, db_repos, api, api_name):
        body = upload_files(client, api, api_name, db_repos, [("report.txt", b"one"), ("report.txt", b"two")])

        created = body["created_resources"]
        assert [r["uri"] for r in created] == ["report.txt", "report-2.txt"]
        assert [r["original_filename"] for r in created] == ["report.txt", "report.txt"]
        assert [content_of(client, api, db_repos, r["resource_id"]) for r in created] == [b"one", b"two"]
        assert [db_repos.db.get(Resource, r["resource_id"]).name for r in created] == ["report", "report-2"]

    def test_a_file_without_a_row_is_neither_adopted_nor_overwritten(self, client, db_repos, api):
        folder = db_repos.add_folder("docs")

        body = upload_files(client, api, "internal", db_repos, [("inner.txt", b"new")], folder)

        assert [r["uri"] for r in body["created_resources"]] == ["inner-2.txt"]
        assert (db_repos.own / "docs" / "inner.txt").read_text() == f"inner {db_repos.own_id}"
        assert (db_repos.own / "docs" / "inner-2.txt").read_bytes() == b"new"

    def test_the_name_of_a_row_whose_file_is_lost_is_not_reused(self, client, db_repos, api):
        db_repos.add_resource("lost.txt")

        body = upload_files(client, api, "internal", db_repos, [("lost.txt", b"new")])

        assert [r["uri"] for r in body["created_resources"]] == ["lost-2.txt"]
        assert not (db_repos.own / "lost.txt").exists()

    def test_a_failed_commit_leaves_the_file_of_the_same_name_at_the_root(self, db_repos, mocker):
        folder_id = db_repos.add_folder("docs").folder_id
        repository_id = db_repos.repository.repository_id
        db_repos.db.commit()
        before = snapshot(db_repos, folders=True)
        mocker.patch("services.resource_service.ResourceRepository.commit", side_effect=refusal())

        with pytest.raises(IntegrityError):
            ResourceService.create_multiple_resources(
                [upload("keep.txt", b"new"), upload("new.txt", b"new")], repository_id, db_repos.db,
                folder_id=folder_id,
            )

        assert snapshot(db_repos, folders=True) == before

    def test_a_commit_with_an_unknown_outcome_keeps_the_file(self, db_repos, mocker):
        repository_id = db_repos.repository.repository_id
        db_repos.db.commit()
        lost = lose_the_reply_of_the_commit(mocker, db_repos.db)

        with pytest.raises(OperationalError):
            ResourceService.create_multiple_resources([upload("new.txt", b"new")], repository_id, db_repos.db)

        mocker.stop(lost)
        resource = db_repos.db.scalars(select(Resource).where(Resource.repository_id == repository_id)).one()
        assert (db_repos.own / resource.uri).read_bytes() == b"new"

    def test_a_row_that_breaks_the_transaction_leaves_no_file_of_the_batch(self, db_repos, mocker):
        repository_id = db_repos.repository.repository_id
        db_repos.db.commit()
        before = snapshot(db_repos, folders=True)
        create = ResourceRepository.create

        def create_and_break_the_second(db, resource):
            if resource.uri == "two.txt":
                resource.repository_id = -1  # the flush fails: every later statement needs a rollback
            return create(db, resource)

        mocker.patch.object(ResourceRepository, "create", side_effect=create_and_break_the_second)

        with pytest.raises(PendingRollbackError):
            ResourceService.create_multiple_resources(
                [upload("one.txt", b"1"), upload("two.txt", b"2")], repository_id, db_repos.db
            )

        assert snapshot(db_repos, folders=True) == before

    def test_a_row_that_cannot_be_saved_leaves_no_file(self, db_repos, mocker):
        repository_id = db_repos.repository.repository_id
        db_repos.db.commit()
        before = snapshot(db_repos, folders=True)
        mocker.patch("services.resource_service.ResourceRepository.create", side_effect=RuntimeError("no row"))

        created, failed = ResourceService.create_multiple_resources(
            [upload("new.txt", b"new")], repository_id, db_repos.db
        )

        assert created == []
        assert failed == [{"filename": "new.txt", "error": "no row"}]
        assert snapshot(db_repos, folders=True) == before


class TestDelete:
    @pytest.mark.parametrize("api_name", APIS)
    def test_delete_in_a_folder_leaves_the_same_name_at_the_root(self, client, db_repos, api, api_name):
        folder = db_repos.add_folder("docs")
        at_root = db_repos.add_resource("a.txt", content=b"root").resource_id
        in_folder = db_repos.add_resource("a.txt", folder=folder, content=b"in docs").resource_id
        headers, url = api[api_name]

        response = client.delete(f"{url(db_repos)}/{in_folder}", headers=headers)

        assert response.status_code == 200, response.text
        assert not (db_repos.own / "docs" / "a.txt").exists()
        assert content_of(client, api, db_repos, at_root) == b"root"

    def test_a_shared_file_stays_until_its_last_row(self, db_repos):
        first = db_repos.add_resource("shared.txt", content=b"shared").resource_id
        second = db_repos.add_resource("shared.txt").resource_id

        assert ResourceService.delete_resource(first, db_repos.db) is True
        assert (db_repos.own / "shared.txt").read_bytes() == b"shared"

        assert ResourceService.delete_resource(second, db_repos.db) is True
        assert not (db_repos.own / "shared.txt").exists()

    def test_a_file_shared_through_an_old_path_in_the_uri_stays(self, db_repos):
        folder = db_repos.add_folder("docs")
        nested = db_repos.add_resource("docs/inner.txt").resource_id
        db_repos.add_resource("inner.txt", folder=folder)

        assert ResourceService.delete_resource(nested, db_repos.db) is True

        assert (db_repos.own / "docs" / "inner.txt").exists()

    def test_a_row_without_its_file_is_deleted(self, db_repos):
        resource_id = db_repos.add_resource("lost.txt").resource_id

        assert ResourceService.delete_resource(resource_id, db_repos.db) is True

        assert db_repos.db.get(Resource, resource_id) is None

    def test_deleting_a_folder_deletes_its_documents_and_no_other(self, db_repos):
        folder = db_repos.add_folder("docs")
        at_root = db_repos.add_resource("inner.txt", content=b"root").resource_id
        ids = [
            db_repos.add_resource("inner.txt", folder=folder).resource_id,
            db_repos.add_resource("inner.txt", folder=folder).resource_id,
            db_repos.add_resource("second.txt", folder=folder, content=b"2").resource_id,
        ]
        folder_id = folder.folder_id

        FolderService.delete_folder(folder_id, db_repos.db)

        assert [db_repos.db.get(Resource, resource_id) for resource_id in ids] == [None, None, None]
        assert db_repos.db.get(Resource, at_root) is not None
        assert not (db_repos.own / "docs").exists()
        assert (db_repos.own / "inner.txt").read_bytes() == b"root"


class TestMove:
    def test_move_onto_an_existing_name_keeps_both(self, client, db_repos, api):
        folder = db_repos.add_folder("docs")
        moving = db_repos.add_resource("a.txt", content=b"from the root").resource_id
        staying = db_repos.add_resource("a.txt", folder=folder, content=b"already there").resource_id
        headers, url = api["internal"]

        response = client.post(
            f"{url(db_repos)}/{moving}/move", data={"new_folder_id": str(folder.folder_id)}, headers=headers
        )

        assert response.status_code == 200, response.text
        assert content_of(client, api, db_repos, staying) == b"already there"
        assert content_of(client, api, db_repos, moving) == b"from the root"
        resource = db_repos.db.get(Resource, moving)
        assert (resource.uri, resource.name, resource.folder_id) == ("a-2.txt", "a-2", folder.folder_id)
        assert response.json()["uri"] == "a-2.txt"
        assert not (db_repos.own / "a.txt").exists()

    def test_move_to_the_same_folder_changes_nothing(self, db_repos):
        folder = db_repos.add_folder("docs")
        resource_id = db_repos.add_resource("a.txt", folder=folder, content=b"a").resource_id
        before = snapshot(db_repos, folders=True)

        result = move(db_repos, resource_id, folder)

        assert result["uri"] == "a.txt"
        assert snapshot(db_repos, folders=True) == before

    def test_moving_one_of_two_rows_that_share_a_file_copies_it(self, db_repos):
        folder = db_repos.add_folder("docs")
        moving = db_repos.add_resource("shared.txt", content=b"shared").resource_id
        staying = db_repos.add_resource("shared.txt").resource_id

        move(db_repos, moving, folder)

        assert (db_repos.own / "shared.txt").read_bytes() == b"shared"
        assert (db_repos.own / "docs" / "shared.txt").read_bytes() == b"shared"
        assert ResourceService.delete_resource(moving, db_repos.db) is True
        assert (db_repos.own / "shared.txt").read_bytes() == b"shared"
        assert db_repos.db.get(Resource, staying).folder_id is None

    def test_a_row_without_its_file_moves_without_adopting_another(self, db_repos):
        folder = db_repos.add_folder("docs")
        resource_id = db_repos.add_resource("inner.txt").resource_id
        before = snapshot(db_repos, folders=True)

        move(db_repos, resource_id, folder)

        resource = db_repos.db.get(Resource, resource_id)
        assert (resource.uri, resource.folder_id) == ("inner-2.txt", folder.folder_id)
        assert snapshot(db_repos, folders=True) == before

    def test_a_failed_commit_changes_nothing(self, db_repos, mocker):
        folder = db_repos.add_folder("docs")
        folder_id, repository_id = folder.folder_id, db_repos.repository.repository_id
        resource_id = db_repos.add_resource("keep.txt").resource_id
        db_repos.db.commit()
        before = snapshot(db_repos, folders=True)
        commit = mocker.patch.object(db_repos.db, "commit", side_effect=refusal())

        with pytest.raises(ValueError, match="Failed to move resource"):
            ResourceService.move_resource_to_folder(resource_id, repository_id, folder_id, db_repos.db)

        mocker.stop(commit)
        assert snapshot(db_repos, folders=True) == before
        assert db_repos.db.get(Resource, resource_id).folder_id is None

    def test_a_commit_with_an_unknown_outcome_keeps_both_files(self, db_repos, mocker):
        folder_id = db_repos.add_folder("docs").folder_id
        repository_id = db_repos.repository.repository_id
        resource_id = db_repos.add_resource("keep.txt").resource_id
        db_repos.db.commit()
        lost = lose_the_reply_of_the_commit(mocker, db_repos.db)

        with pytest.raises(ValueError, match="Failed to move resource"):
            ResourceService.move_resource_to_folder(resource_id, repository_id, folder_id, db_repos.db)

        mocker.stop(lost)
        assert db_repos.db.get(Resource, resource_id).folder_id == folder_id
        content = f"original {db_repos.own_id}"
        assert (db_repos.own / "docs" / "keep.txt").read_text() == content
        assert (db_repos.own / "keep.txt").read_text() == content

    def test_a_failed_metadata_update_does_not_fail_the_move(self, db_repos, vectors):
        vectors["update_resource_metadata"].side_effect = RuntimeError("vector store down")
        folder = db_repos.add_folder("docs")
        resource_id = db_repos.add_resource("keep.txt").resource_id

        assert move(db_repos, resource_id, folder)["success"] is True

        assert (db_repos.own / "docs" / "keep.txt").exists()


def add_media(repos, folder=None, name="5.mp4", content=b"video", audio=None):
    """A media row of the repository with its file (and audio) in ``folder``."""
    directory = repos.own / folder.name if folder else repos.own
    directory.mkdir(exist_ok=True)
    (directory / name).write_bytes(content)
    if audio is not None:
        (directory / f"{os.path.splitext(name)[0]}_audio.wav").write_bytes(audio)
    media = Media(
        name="clip",
        silo_id=repos.repository.silo_id,
        repository_id=repos.repository.repository_id,
        folder_id=folder.folder_id if folder else None,
        source_type="upload",
        status="ready",
        file_path=str(directory / name),
    )
    repos.db.add(media)
    repos.db.flush()
    return media.media_id


def move_media(repos, media_id, folder):
    return MediaService.move_media_to_folder(
        repos.app.app_id, media_id, repos.repository.repository_id, folder.folder_id if folder else None, repos.db
    )


class TestMoveMedia:
    def test_move_onto_existing_names_keeps_every_file(self, db_repos):
        folder = db_repos.add_folder("docs")
        (db_repos.own / "docs" / "5.mp4").write_bytes(b"other video")
        media_id = add_media(db_repos, audio=b"audio")

        move_media(db_repos, media_id, folder)

        docs = db_repos.own / "docs"
        assert db_repos.db.get(Media, media_id).file_path == str(docs / "5-2.mp4")
        assert (docs / "5.mp4").read_bytes() == b"other video"
        assert (docs / "5-2.mp4").read_bytes() == b"video"
        assert (docs / "5-2_audio.wav").read_bytes() == b"audio"
        assert not (db_repos.own / "5.mp4").exists()
        assert not (db_repos.own / "5_audio.wav").exists()

    def test_an_existing_audio_file_is_not_overwritten(self, db_repos):
        folder = db_repos.add_folder("docs")
        (db_repos.own / "docs" / "5_audio.wav").write_bytes(b"other audio")
        media_id = add_media(db_repos, audio=b"audio")

        move_media(db_repos, media_id, folder)

        docs = db_repos.own / "docs"
        assert (docs / "5_audio.wav").read_bytes() == b"other audio"
        assert (docs / "5-2_audio.wav").read_bytes() == b"audio"
        assert (docs / "5-2.mp4").read_bytes() == b"video"

    def test_a_failed_commit_changes_nothing(self, db_repos, mocker):
        folder = db_repos.add_folder("docs")
        folder_id, app_id = folder.folder_id, db_repos.app.app_id
        repository_id = db_repos.repository.repository_id
        media_id = add_media(db_repos, audio=b"audio")
        db_repos.db.commit()
        before = snapshot(db_repos, folders=True)
        commit = mocker.patch.object(db_repos.db, "commit", side_effect=refusal())

        with pytest.raises(ValueError, match="Failed to move media"):
            MediaService.move_media_to_folder(app_id, media_id, repository_id, folder_id, db_repos.db)

        mocker.stop(commit)
        assert snapshot(db_repos, folders=True) == before
        assert db_repos.db.get(Media, media_id).folder_id is None

    def test_a_commit_with_an_unknown_outcome_keeps_both_files(self, db_repos, mocker):
        folder = db_repos.add_folder("docs")
        folder_id, app_id = folder.folder_id, db_repos.app.app_id
        repository_id = db_repos.repository.repository_id
        media_id = add_media(db_repos, audio=b"audio")
        db_repos.db.commit()
        lost = lose_the_reply_of_the_commit(mocker, db_repos.db)

        with pytest.raises(ValueError, match="Failed to move media"):
            MediaService.move_media_to_folder(app_id, media_id, repository_id, folder_id, db_repos.db)

        mocker.stop(lost)
        assert db_repos.db.get(Media, media_id).file_path == str(db_repos.own / "docs" / "5.mp4")
        for directory in (db_repos.own, db_repos.own / "docs"):
            assert (directory / "5.mp4").read_bytes() == b"video"
            assert (directory / "5_audio.wav").read_bytes() == b"audio"

    def test_an_upload_commit_with_an_unknown_outcome_keeps_the_file(self, db_repos, mocker):
        repository_id = db_repos.repository.repository_id
        db_repos.db.commit()
        lose_the_reply_of_the_commit(mocker, db_repos.db)

        created, failed = upload_media(db_repos, "clip.mp4")

        mocker.stopall()
        assert (created, len(failed)) == ([], 1)
        media = db_repos.db.scalars(select(Media).where(Media.repository_id == repository_id)).one()
        with open(media.file_path, "rb") as stored:
            assert stored.read() == b"video"

    def test_a_refused_upload_commit_removes_the_file(self, db_repos, mocker):
        db_repos.db.commit()
        before = snapshot(db_repos, folders=True)
        mocker.patch.object(db_repos.db, "commit", side_effect=refusal())

        created, failed = upload_media(db_repos, "clip.mp4")

        assert (created, len(failed)) == ([], 1)
        assert snapshot(db_repos, folders=True) == before

    def test_a_path_outside_the_repository_is_reported_as_a_file_problem(self, db_repos):
        folder = db_repos.add_folder("docs")
        media_id = add_media(db_repos)
        db_repos.db.get(Media, media_id).file_path = str(db_repos.other / "keep.txt")
        db_repos.db.commit()

        with pytest.raises(HTTPException) as exc:
            move_media(db_repos, media_id, folder)

        assert (exc.value.status_code, exc.value.detail) == (400, UNSAFE_FILE_MSG)

    def test_a_failed_metadata_update_does_not_fail_the_move(self, db_repos, vectors):
        vectors["update_media_metadata"].side_effect = RuntimeError("vector store down")
        folder = db_repos.add_folder("docs")
        media_id = add_media(db_repos)

        assert move_media(db_repos, media_id, folder)["success"] is True

        assert (db_repos.own / "docs" / "5.mp4").read_bytes() == b"video"


def upload_media(repos, name, content=b"video"):
    file = MagicMock(filename=name)
    file.read = AsyncMock(return_value=content)
    return asyncio.run(
        MediaService.upload_media_files(repos.repository.repository_id, [file], None, repos.db, MagicMock(), None)
    )


def delete_media(repos, media_id):
    return MediaService.delete_media(media_id, repos.app.app_id, repos.repository.repository_id, repos.db)


class TestDeleteMedia:
    def test_video_and_audio_are_removed(self, db_repos):
        media_id = add_media(db_repos, audio=b"audio")

        assert delete_media(db_repos, media_id) is True

        assert db_repos.db.get(Media, media_id) is None
        assert not (db_repos.own / "5.mp4").exists()
        assert not (db_repos.own / "5_audio.wav").exists()

    def test_files_shared_with_another_row_stay(self, db_repos):
        first = add_media(db_repos, audio=b"audio")
        second = add_media(db_repos, audio=b"audio")

        assert delete_media(db_repos, first) is True
        assert (db_repos.own / "5.mp4").read_bytes() == b"video"
        assert (db_repos.own / "5_audio.wav").read_bytes() == b"audio"

        assert delete_media(db_repos, second) is True
        assert not (db_repos.own / "5.mp4").exists()

    def test_a_failed_commit_keeps_the_files(self, db_repos, mocker):
        media_id = add_media(db_repos, audio=b"audio")
        db_repos.db.commit()
        before = snapshot(db_repos, folders=True)
        failing = mocker.patch.object(db_repos.db, "commit", side_effect=refusal())

        with pytest.raises(HTTPException) as exc:
            delete_media(db_repos, media_id)

        assert exc.value.status_code == 500
        mocker.stop(failing)
        assert snapshot(db_repos, folders=True) == before
        assert db_repos.db.get(Media, media_id) is not None


class TestBusyRepository:
    """A repository locked by somebody else answers 409 after the timeout and nothing changes."""

    @pytest.fixture
    def held(self, db_repos, monkeypatch):
        from services import repository_storage

        monkeypatch.setattr(repository_storage, "LOCK_TIMEOUT_SECONDS", 1)
        holder = SessionLocal()
        repository_storage.RepositoryRepository.lock_repository(
            holder, db_repos.repository.repository_id, timeout_seconds=5
        )
        yield
        holder.rollback()
        holder.close()

    @pytest.mark.parametrize("api_name", APIS)
    def test_upload(self, client, db_repos, api, api_name, held):
        headers, url = api[api_name]
        before = snapshot(db_repos, folders=True)

        response = client.post(url(db_repos), files=[("files", ("a.txt", b"a", "text/plain"))], headers=headers)

        assert response.status_code == 409, response.text
        assert "busy" in response.json()["detail"]
        assert snapshot(db_repos, folders=True) == before

    @pytest.mark.parametrize("api_name", APIS)
    def test_delete(self, client, db_repos, api, api_name, held, vectors):
        headers, url = api[api_name]
        resource_id = db_repos.add_resource("keep.txt").resource_id
        db_repos.db.commit()

        response = client.delete(f"{url(db_repos)}/{resource_id}", headers=headers)

        assert response.status_code == 409, response.text
        assert (db_repos.own / "keep.txt").exists()
        vectors["delete_resource"].assert_not_called()

    def test_document_move(self, db_repos, held, vectors):
        folder = db_repos.add_folder("docs")
        resource_id = db_repos.add_resource("keep.txt").resource_id
        db_repos.db.commit()
        before = snapshot(db_repos, folders=True)

        with pytest.raises(HTTPException) as exc:
            move(db_repos, resource_id, folder)

        assert exc.value.status_code == 409
        assert snapshot(db_repos, folders=True) == before
        vectors["update_resource_metadata"].assert_not_called()

    def test_media_move(self, db_repos, held):
        folder = db_repos.add_folder("docs")
        media_id = add_media(db_repos)
        db_repos.db.commit()
        before = snapshot(db_repos, folders=True)

        with pytest.raises(HTTPException) as exc:
            move_media(db_repos, media_id, folder)

        assert exc.value.status_code == 409
        assert snapshot(db_repos, folders=True) == before

    def test_media_upload(self, db_repos, held):
        db_repos.db.commit()
        before = snapshot(db_repos, folders=True)

        created, failed = upload_media(db_repos, "clip.mp4")

        assert created == []
        assert [f["filename"] for f in failed] == ["clip.mp4"]
        assert "busy" in failed[0]["error"]
        assert snapshot(db_repos, folders=True) == before

    def test_media_delete(self, db_repos, held, mocker):
        unindex = mocker.patch.object(silo_service.SiloService, "delete_media")
        media_id = add_media(db_repos)
        db_repos.db.commit()
        before = snapshot(db_repos, folders=True)

        with pytest.raises(HTTPException) as exc:
            delete_media(db_repos, media_id)

        assert exc.value.status_code == 409
        assert snapshot(db_repos, folders=True) == before
        unindex.assert_not_called()

    def test_app_deletion_answers_409(self, client, db_repos, owner_headers, held):
        resource_id = db_repos.add_resource("keep.txt").resource_id
        db_repos.db.commit()
        before = snapshot(db_repos, folders=True)

        response = client.delete(f"/internal/apps/{db_repos.app.app_id}", headers=owner_headers)

        assert response.status_code == 409, response.text
        assert "busy" in response.json()["detail"]
        assert snapshot(db_repos, folders=True) == before
        assert db_repos.db.get(Resource, resource_id) is not None


# ----- real concurrency: committed rows and one session per thread -----


@pytest.fixture
def committed(test_engine, tmp_path):
    """Guarded storage for one repository whose rows are really committed, removed afterwards."""
    session = SessionLocal()
    configure_factories(session)
    app = AppFactory()
    silo = SiloFactory(app=app)
    repository = Repository(name="repo", app_id=app.app_id, silo_id=silo.silo_id, type="repo", status="active")
    session.add(repository)
    session.commit()
    repository_id, silo_id, owner = repository.repository_id, silo.silo_id, app.owner
    try:
        with storage.guarded_storage(tmp_path, repository_id, repository_id + 1_000_000) as repos:
            yield repos
    finally:
        session.rollback()
        session.query(Resource).filter(Resource.repository_id == repository_id).delete()
        session.query(Folder).filter(Folder.repository_id == repository_id).delete()
        session.query(Repository).filter(Repository.repository_id == repository_id).delete()
        session.query(Silo).filter(Silo.silo_id == silo_id).delete()
        session.delete(app)
        session.delete(owner)
        session.commit()
        session.close()


def in_own_session(operation):
    def call():
        db = SessionLocal()
        try:
            return operation(db)
        finally:
            db.close()

    return call


def rows(repos):
    db = SessionLocal()
    try:
        statement = select(Resource).where(Resource.repository_id == repos.own_id).order_by(Resource.resource_id)
        return [(r.resource_id, r.uri, r.folder_id) for r in db.scalars(statement)]
    finally:
        db.close()


def commit_rows(*objects):
    db = SessionLocal()
    try:
        db.add_all(objects)
        db.commit()
        return [getattr(o, "resource_id", None) or o.folder_id for o in objects]
    finally:
        db.close()


def upload_one(repository_id, content):
    def operation(db):
        created, failed = ResourceService.create_multiple_resources(
            [upload("report.txt", content)], repository_id, db
        )
        assert failed == []
        return created[0].uri

    return in_own_session(operation)


class TestSimultaneousRequests:
    def test_uploads_of_one_name_each_keep_their_row_and_content(self, committed):
        contents = [f"upload {n}".encode() for n in range(6)]

        names = committed.run_in_threads(*[upload_one(committed.own_id, content) for content in contents])

        assert sorted(names) == ["report-2.txt", "report-3.txt", "report-4.txt", "report-5.txt",
                                 "report-6.txt", "report.txt"]
        assert [(committed.own / name).read_bytes() for name in names] == contents
        assert sorted(uri for _, uri, _ in rows(committed)) == sorted(names)

    def test_moves_onto_one_name_keep_both_files(self, committed):
        folder_ids = commit_rows(*[Folder(name=name, repository_id=committed.own_id) for name in ("a", "b", "c")])
        resources = []
        for folder_id, name in zip(folder_ids[:2], ("a", "b")):
            (committed.own / name).mkdir()
            (committed.own / name / "x.txt").write_text(name)
            resources.append(Resource(name="x", uri="x.txt", repository_id=committed.own_id, folder_id=folder_id))
        ids = commit_rows(*resources)

        def moving(resource_id):
            return in_own_session(
                lambda db: ResourceService.move_resource_to_folder(resource_id, committed.own_id, folder_ids[2], db)
            )

        committed.run_in_threads(*[moving(resource_id) for resource_id in ids])

        moved = rows(committed)
        assert [folder_id for _, _, folder_id in moved] == [folder_ids[2]] * 2
        assert [(committed.own / "c" / uri).read_text() for _, uri, _ in moved] == ["a", "b"]
        assert sorted(uri for _, uri, _ in moved) == ["x-2.txt", "x.txt"]

    def test_deleting_both_rows_of_a_shared_file_removes_it(self, committed):
        ids = commit_rows(*[Resource(name="keep", uri="keep.txt", repository_id=committed.own_id) for _ in "ab"])

        results = committed.run_in_threads(
            *[in_own_session(lambda db, i=i: ResourceService.delete_resource(i, db)) for i in ids]
        )

        assert results == [True, True]
        assert rows(committed) == []
        assert not (committed.own / "keep.txt").exists()

    def test_the_lock_is_free_while_indexing(self, committed, vectors):
        from repositories.repository_repository import _REPOSITORY_LOCK_NAMESPACE

        free = []

        def index(_resource):
            db = SessionLocal()
            try:
                free.append(db.scalar(select(func.pg_try_advisory_xact_lock(
                    _REPOSITORY_LOCK_NAMESPACE, committed.own_id
                ))))
            finally:
                db.close()

        vectors["index_resource"].side_effect = index

        upload_one(committed.own_id, b"x")()

        assert free == [True]


# Every route that needs a slot: (method, url of the internal or public API, extra request arguments)
SLOT_ROUTES = [
    ("post", "internal", "/repositories/{repository}/resources", {"files": True}),
    ("post", "public", "/resources/{repository}", {"files": True}),
    ("delete", "internal", "/repositories/{repository}/resources/{resource}", {}),
    ("delete", "public", "/resources/{repository}/{resource}", {}),
    ("delete", "internal", "/repositories/{repository}/media/{media}", {}),
    ("delete", "public", "/repositories/{repository}/media/{media}", {}),
    ("delete", "internal", "/repositories/{repository}/folders/{folder}", {}),
]


class TestNoFreeSlot:
    """With every slot taken and no room to wait, only those allowed to make the request learn it."""

    @pytest.fixture(autouse=True)
    def no_slot(self, monkeypatch):
        from routers.controls import upload_bulkhead

        for name in ("UPLOADS", "DELETIONS"):
            monkeypatch.setattr(upload_bulkhead, name, upload_bulkhead.Bulkhead(name, 0, max_waiting=0))

    @pytest.fixture
    def target(self, db_repos):
        folder_id = db_repos.add_folder("docs").folder_id
        ids = {
            "repository": db_repos.repository.repository_id,
            "resource": db_repos.add_resource("keep.txt").resource_id,
            "media": add_media(db_repos),
            "folder": folder_id,
        }
        db_repos.db.commit()
        return ids

    def send(self, client, repos, route, headers, ids):
        method, api_name, path, options = route
        base = f"/internal/apps/{repos.app.app_id}" if api_name == "internal" else f"/public/v1/app/{repos.app.app_id}"
        kwargs = {"files": [("files", ("a.txt", b"a", "text/plain"))]} if options else {}
        return getattr(client, method)(base + path.format(**ids), headers=headers, **kwargs)

    @pytest.mark.parametrize("route", SLOT_ROUTES, ids=lambda r: f"{r[0]}-{r[1]}-{r[2].split('/')[-1]}")
    def test_authorized_requests_are_refused(self, client, db_repos, api, target, route):
        before = snapshot(db_repos, folders=True)

        response = self.send(client, db_repos, route, api[route[1]][0], target)

        assert response.status_code == 503, response.text
        assert response.headers["Retry-After"]
        assert snapshot(db_repos, folders=True) == before

    @pytest.mark.parametrize("route", SLOT_ROUTES, ids=lambda r: f"{r[0]}-{r[1]}-{r[2].split('/')[-1]}")
    def test_access_is_checked_first(self, client, db_repos, api, target, route):
        headers = {"X-API-KEY": "not-a-key"} if route[1] == "public" else {}

        response = self.send(client, db_repos, route, headers, target)

        assert response.status_code == 401, response.text

    @pytest.mark.parametrize("route", [r for r in SLOT_ROUTES if r[1] == "internal"], ids=lambda r: r[2])
    def test_a_viewer_is_refused_before_waiting(self, client, db, db_repos, api, target, route, fake_user):
        collaboration = db.query(AppCollaborator).filter_by(app_id=db_repos.app.app_id).one()
        collaboration.role = CollaborationRole.VIEWER
        db_repos.app.owner_id = db_repos.other_app.owner_id
        db.commit()

        response = self.send(client, db_repos, route, api["internal"][0], target)

        assert response.status_code == 403, response.text


@pytest.mark.parametrize("what", ["upload", "document", "media"])
def test_another_apps_repository_is_not_found(client, db_repos, api, what):
    """The caller's own key and app in the URL, but a repository and rows of another app."""
    db, other_id = db_repos.db, db_repos.other_id
    document = Resource(name="keep", uri="keep.txt", repository_id=other_id)
    video = db_repos.other / "9.mp4"
    media = Media(
        name="clip", silo_id=db.get(Repository, other_id).silo_id, repository_id=other_id,
        source_type="upload", status="ready", file_path=str(video),
    )
    db.add_all([document, media])
    db.commit()
    with db_repos.setting_up():
        video.write_bytes(b"video")
    document_id, media_id = document.resource_id, media.media_id
    before = snapshot(db_repos)
    base, headers = f"/public/v1/app/{db_repos.app.app_id}", api["public"][0]

    if what == "upload":
        files = [("files", ("a.txt", b"a", "text/plain"))]
        response = client.post(f"{base}/resources/{other_id}", files=files, headers=headers)
    elif what == "document":
        response = client.delete(f"{base}/resources/{other_id}/{document_id}", headers=headers)
    else:
        response = client.delete(f"{base}/repositories/{other_id}/media/{media_id}", headers=headers)

    assert response.status_code == 404, response.text
    assert response.json()["detail"] == "Repository not found"
    db.expire_all()
    assert db.get(Resource, document_id) and db.get(Media, media_id)
    assert snapshot(db_repos) == before


def wait_for_a_blocked_lock(timeout=4):
    """Return once some transaction is waiting for an advisory lock."""
    deadline = time.monotonic() + timeout
    with SessionLocal() as db:
        while not db.scalar(text("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted")):
            assert time.monotonic() < deadline, "nobody is waiting for the lock"
            db.rollback()
            time.sleep(0.02)


def while_the_lock_is_held(repos, operation, meanwhile):
    """Start ``operation`` in a thread, let ``meanwhile(db)`` commit under the lock it is waiting for."""
    from repositories.repository_repository import RepositoryRepository

    outcome = []
    thread = threading.Thread(target=lambda: outcome.append(in_own_session(operation)()), daemon=True)
    repos.threads.append(thread)
    with SessionLocal() as holder:
        RepositoryRepository.lock_repository(holder, repos.own_id, timeout_seconds=5)
        thread.start()
        wait_for_a_blocked_lock()
        meanwhile(holder)
        holder.commit()
    thread.join(20)
    assert not thread.is_alive()
    return outcome


class TestRowReadAgainUnderTheLock:
    """Somebody moves the document while the request waits: the file where it is now is the one affected."""

    @pytest.fixture
    def moved(self, committed):
        """A document in folder ``x``; calling ``moved[1](db)`` moves it to ``y`` and leaves a bystander."""
        ids = commit_rows(*[Folder(name=name, repository_id=committed.own_id) for name in "xyz"])
        for name in "xyz":
            (committed.own / name).mkdir()
        (committed.own / "x" / "a.txt").write_text("the document")
        [resource_id] = commit_rows(
            Resource(name="a", uri="a.txt", repository_id=committed.own_id, folder_id=ids[0])
        )

        def move_to_y(db):
            os.rename(committed.own / "x" / "a.txt", committed.own / "y" / "a.txt")
            (committed.own / "x" / "a.txt").write_text("bystander")
            db.get(Resource, resource_id).folder_id = ids[1]

        return resource_id, move_to_y, ids

    def test_delete(self, committed, moved):
        resource_id, move_to_y, _ = moved

        result = while_the_lock_is_held(
            committed, lambda db: ResourceService.delete_resource(resource_id, db), move_to_y
        )

        assert result == [True]
        assert rows(committed) == []
        assert not (committed.own / "y" / "a.txt").exists()
        assert (committed.own / "x" / "a.txt").read_text() == "bystander"

    def test_move(self, committed, moved):
        resource_id, move_to_y, folder_ids = moved

        while_the_lock_is_held(
            committed,
            lambda db: ResourceService.move_resource_to_folder(resource_id, committed.own_id, folder_ids[2], db),
            move_to_y,
        )

        assert rows(committed) == [(resource_id, "a.txt", folder_ids[2])]
        assert (committed.own / "z" / "a.txt").read_text() == "the document"
        assert not (committed.own / "y" / "a.txt").exists()
        assert (committed.own / "x" / "a.txt").read_text() == "bystander"


def _handlers_that_take_the_repository_lock():
    from routers.internal import apps, folders, repositories
    from routers.public.v1 import repositories as public_repositories
    from routers.public.v1 import resources

    return [
        apps.delete_app,
        folders.delete_folder,
        repositories.upload_resources,
        repositories.move_resource,
        repositories.delete_resource,
        repositories.move_media,
        repositories.delete_media,
        public_repositories.move_media,
        public_repositories.delete_media,
        resources.create_multiple_resources,
        resources.delete_resource,
    ]


@pytest.mark.parametrize("handler", _handlers_that_take_the_repository_lock(), ids=lambda f: f.__qualname__)
def test_waiting_for_the_lock_never_blocks_the_event_loop(handler):
    """FastAPI runs a plain ``def`` handler in a worker thread."""
    assert not asyncio.iscoroutinefunction(handler), f"{handler.__module__}.{handler.__name__}"


async def test_user_deletion_runs_off_the_event_loop(mocker):
    from routers.internal import admin

    calls = []

    def delete_user(*_args, **_kwargs):
        with pytest.raises(RuntimeError):
            asyncio.get_running_loop()
        calls.append(1)

    mocker.patch.object(admin, "_ensure_can_act_on_user", AsyncMock())
    mocker.patch.object(admin, "user_ref")
    mocker.patch.object(admin, "action_log")
    mocker.patch.object(admin.AdminUserDetailRepository, "get_owned_apps", return_value=[])
    mocker.patch.object(admin.UserService, "delete_user", side_effect=delete_user)
    actor = SimpleNamespace(identity=SimpleNamespace(id="1", email="admin@test.com"))

    await admin.delete_user(5, actor, MagicMock())

    assert calls == [1]
