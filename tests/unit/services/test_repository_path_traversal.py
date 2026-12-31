"""Folder and file names must never make a repository operation leave its own folder.

SAFETY: these cases describe deletes and moves of paths such as ``/``. The ``repos`` fixture (see
``tests/_repository_storage.py``) refuses and reports any destructive call outside repository 1 of the test's
temp directory, so a regression fails the test instead of deleting real files. Keep every case on it.
"""

import os
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException
from models.resource import Resource
from services import (
    folder_service,
    repository_service,
    resource_service,
    silo_service,
)
from services.folder_service import FolderService
from services.media_service import MediaService
from services.repository_service import RepositoryService
from services.repository_storage import remove_files
from services.resource_service import ResourceService
from utils.path_safety import UnsafePathError, repository_entry_path

from tests import _repository_storage as storage
from tests._repository_storage import snapshot, stored_folder, upload

repos = storage.repos  # the guarded fixture

UNSAFE_NAMES = ["..", ".", "/", "../2", "a/b", "/abs", "a\\b", "..\\2", "a\x00b", "a\nb"]
# Paths as Folder.get_path() returns them for names stored before they were validated.
UNSAFE_STORED_PATHS = ["..", ".", "/", "../2", "docs/..", "docs/../../2", "docs//", "/abs"]


class TestRepositoryEntryPath:
    @pytest.mark.parametrize("path", UNSAFE_STORED_PATHS + ["", "a\x00b"])
    def test_refuses_unsafe_paths(self, tmp_path, path):
        with pytest.raises(UnsafePathError):
            repository_entry_path(str(tmp_path), path)

    def test_refuses_a_symlink_that_leaves_the_repository(self, tmp_path):
        (tmp_path / "repo").mkdir()
        (tmp_path / "repo" / "link").symlink_to(tmp_path)
        with pytest.raises(UnsafePathError):
            repository_entry_path(str(tmp_path / "repo"), "link", "x.txt")

    def test_joins_ordinary_parts(self, tmp_path):
        expected = os.path.realpath(tmp_path / "docs" / "2026" / "a..b.txt")
        assert repository_entry_path(str(tmp_path), "docs/2026", "a..b.txt") == expected


@pytest.mark.usefixtures("repos")
class TestFolderNames:
    @pytest.mark.parametrize("name", UNSAFE_NAMES)
    def test_create_rejects_unsafe_name(self, mocker, name):
        mocker.patch.object(folder_service.RepositoryRepository, "get_by_id", return_value=MagicMock())
        mocker.patch.object(folder_service.FolderRepository, "check_name_conflict", return_value=False)
        create = mocker.patch.object(folder_service.FolderRepository, "create")

        with pytest.raises(HTTPException) as exc:
            FolderService.create_folder(1, name, None, MagicMock())

        assert exc.value.status_code == 400
        create.assert_not_called()

    @pytest.mark.parametrize("name", UNSAFE_NAMES)
    def test_rename_rejects_unsafe_name(self, mocker, repos, name):
        folder = stored_folder(mocker, "docs")
        mocker.patch.object(folder_service.FolderRepository, "check_name_conflict", return_value=False)
        mocker.patch.object(folder_service.FolderRepository, "update")
        before = snapshot(repos, folders=True)

        with pytest.raises(HTTPException) as exc:
            FolderService.update_folder(7, name, MagicMock())

        assert exc.value.status_code == 400
        assert folder.name == "docs"
        assert snapshot(repos, folders=True) == before

    @pytest.mark.parametrize("name", ["Informes 2026", "año.v1", "..hidden", "a..b", "Ñandú (1)"])
    def test_create_accepts_ordinary_name(self, mocker, name):
        mocker.patch.object(folder_service.RepositoryRepository, "get_by_id", return_value=MagicMock())
        mocker.patch.object(folder_service.FolderRepository, "check_name_conflict", return_value=False)
        create = mocker.patch.object(folder_service.FolderRepository, "create")

        FolderService.create_folder(1, name, None, MagicMock())

        assert create.call_args.args[1].name == name


class TestStoredFolders:
    @pytest.mark.parametrize("path", UNSAFE_STORED_PATHS)
    def test_delete_leaves_files_alone_and_removes_the_row(self, mocker, repos, path):
        folder = stored_folder(mocker, path)
        mocker.patch.object(FolderService, "_delete_all_resources_in_folder")
        delete = mocker.patch.object(folder_service.FolderRepository, "delete")
        before = snapshot(repos)
        db = MagicMock()

        FolderService.delete_folder(7, db)

        assert snapshot(repos) == before
        delete.assert_called_once_with(db, folder)

    def test_delete_ordinary_folder_still_removes_it(self, mocker, repos):
        stored_folder(mocker, "docs")
        mocker.patch.object(FolderService, "_delete_all_resources_in_folder")
        mocker.patch.object(folder_service.FolderRepository, "delete")
        (repos.base / "1" / "docs" / "inner.txt").unlink()  # the mocked removal of its documents

        FolderService.delete_folder(7, MagicMock())

        assert not (repos.base / "1" / "docs").exists()
        assert (repos.base / "1" / "keep.txt").exists()

    @pytest.mark.parametrize("path", UNSAFE_STORED_PATHS)
    def test_move_folder_touches_nothing(self, mocker, repos, path):
        stored_folder(mocker, path)
        mocker.patch.object(folder_service.FolderRepository, "check_circular_reference", return_value=False)
        mocker.patch.object(folder_service.FolderRepository, "check_name_conflict", return_value=False)
        move = mocker.patch.object(folder_service.FolderRepository, "move_folder")
        before = snapshot(repos)

        with pytest.raises(HTTPException) as exc:
            FolderService.move_folder(7, None, MagicMock())

        assert exc.value.status_code == 400
        assert snapshot(repos) == before
        move.assert_not_called()

    def test_move_resource_into_unsafe_folder_is_refused(self, mocker, repos):
        resource = Resource(resource_id=5, uri="keep.txt", repository_id=1, folder_id=None)
        mocker.patch.object(ResourceService, "get_repository_resource", return_value=resource)
        mocker.patch.object(ResourceService, "get_resource", return_value=resource)
        mocker.patch.object(FolderService, "validate_folder_access", return_value=True)
        mocker.patch.object(FolderService, "get_folder_path", return_value="../2")
        before = snapshot(repos)

        with pytest.raises(HTTPException) as exc:
            ResourceService.move_resource_to_folder(5, 1, 7, MagicMock())

        assert exc.value.status_code == 400
        assert snapshot(repos) == before

    def test_move_media_into_unsafe_folder_is_refused(self, mocker, repos):
        source = repos.base / "1" / "9.mp4"
        source.write_text("video")
        media = SimpleNamespace(media_id=9, file_path=str(source), folder_id=None, status="ready")
        mocker.patch.object(MediaService, "get_repository_media", return_value=media)
        mocker.patch.object(MediaService, "_validate_folder_in_repository")
        mocker.patch.object(FolderService, "get_folder_path", return_value="../2")
        before = snapshot(repos)

        with pytest.raises(HTTPException) as exc:
            MediaService.move_media_to_folder(1, 9, 1, 7, MagicMock())

        assert exc.value.status_code == 400
        assert snapshot(repos) == before


class TestFiles:
    @pytest.mark.parametrize(
        "name", ["../2/keep.txt", "../../x.txt", "docs/inner.txt", "a\\b.txt", "a\nb.txt", "a\x00b.txt", "a\x7fb.txt"]
    )
    def test_upload_rejects_unsafe_filename(self, mocker, repos, name):
        create = mocker.patch.object(resource_service.ResourceRepository, "create")
        before = snapshot(repos)

        created, failed = ResourceService.create_multiple_resources([upload(name)], 1, MagicMock())

        assert created == []
        assert failed[0]["filename"] == name
        assert snapshot(repos) == before
        create.assert_not_called()

    def test_upload_into_unsafe_stored_folder_is_refused(self, mocker, repos):
        mocker.patch.object(FolderService, "validate_folder_access", return_value=True)
        mocker.patch.object(FolderService, "get_folder_path", return_value="../2")
        before = snapshot(repos)

        with pytest.raises(HTTPException) as exc:
            ResourceService.create_multiple_resources([upload("x.txt")], 1, MagicMock(), folder_id=7)

        assert exc.value.status_code == 400
        assert snapshot(repos) == before

    def test_ordinary_upload_still_works(self, mocker, repos):
        mocker.patch.object(resource_service.ResourceRepository, "create")
        mocker.patch.object(ResourceService, "_index_resources")

        created, failed = ResourceService.create_multiple_resources(
            [upload("Acta 1..2.txt", b"ok")], 1, MagicMock()
        )

        assert failed == []
        assert created[0].uri == "Acta 1..2.txt"
        assert (repos.base / "1" / "Acta 1..2.txt").read_bytes() == b"ok"

    def test_stored_unsafe_uri_is_not_served(self, mocker, repos):
        mocker.patch.object(
            ResourceService, "get_resource",
            return_value=Resource(resource_id=5, uri="../2/keep.txt", repository_id=1, folder_id=None),
        )

        assert ResourceService.get_resource_file_path(5, MagicMock()) is None

    def test_deleting_stored_unsafe_uri_removes_the_row_only(self, mocker, repos):
        resource = Resource(resource_id=5, uri="../2/keep.txt", repository_id=1, folder_id=None)
        mocker.patch.object(resource_service.ResourceRepository, "get_by_id", return_value=resource)
        mocker.patch.object(resource_service.SiloService, "delete_resource")
        delete = mocker.patch.object(resource_service.ResourceRepository, "delete")

        assert ResourceService.delete_resource(5, MagicMock()) is True

        assert (repos.base / "2" / "keep.txt").exists()
        delete.assert_called_once()

    def test_cleanup_removes_only_the_paths_it_is_given(self, repos):
        created = repos.own / "created.txt"
        created.write_text("new")
        before = snapshot(repos)
        del before["1/created.txt"]

        remove_files([str(created)])

        assert snapshot(repos) == before

    def test_deleting_a_repository_leaves_the_others(self, mocker, repos):
        repos.allow_repository_delete()
        mocker.patch.object(repository_service.RepositoryRepository, "delete_resources_by_repository_id")
        mocker.patch.object(repository_service.RepositoryRepository, "delete")
        repository = SimpleNamespace(repository_id=1, app_id=1, silo=None, silo_id=None)

        RepositoryService.delete_repository(repository, MagicMock())

        assert (repos.base / "2" / "keep.txt").exists()
        assert not (repos.base / "1").exists()


class TestOrdinaryMoves:
    def _movable_folder(self, mocker):
        folder = SimpleNamespace(folder_id=7, name="docs", repository_id=1, parent_folder_id=None, status="active")
        parent = SimpleNamespace(folder_id=8, name="archive", repository_id=1, parent_folder_id=None, status="active")
        folders = {7: folder, 8: parent}
        mocker.patch.object(folder_service.FolderRepository, "get_by_id", side_effect=lambda _db, i: folders[i])
        mocker.patch.object(FolderService, "get_folder_path", side_effect=lambda i, _db: folders[i].name)
        mocker.patch.object(folder_service.FolderRepository, "check_circular_reference", return_value=False)
        mocker.patch.object(folder_service.FolderRepository, "check_name_conflict", return_value=False)
        mocker.patch.object(FolderService, "_update_search_metadata")
        return parent

    def test_folder(self, mocker, repos):
        self._movable_folder(mocker)
        mocker.patch.object(folder_service.FolderRepository, "move_folder")

        FolderService.move_folder(7, 8, MagicMock())

        assert (repos.base / "1" / "archive" / "docs" / "inner.txt").read_text() == "inner 1"
        assert not (repos.base / "1" / "docs").exists()

    def test_folder_returns_when_the_database_fails(self, mocker, repos):
        self._movable_folder(mocker)
        mocker.patch.object(folder_service.FolderRepository, "move_folder", side_effect=RuntimeError("db"))
        before = snapshot(repos)

        with pytest.raises(HTTPException) as exc:
            FolderService.move_folder(7, 8, MagicMock())

        assert exc.value.status_code == 500
        assert snapshot(repos) == before

    def test_folder_into_unsafe_parent_is_refused(self, mocker, repos):
        self._movable_folder(mocker).name = ".."
        before = snapshot(repos)

        with pytest.raises(HTTPException) as exc:
            FolderService.move_folder(7, 8, MagicMock())

        assert exc.value.status_code == 400
        assert snapshot(repos) == before

    def test_resource(self, mocker, repos):
        resource = Resource(resource_id=5, uri="keep.txt", repository_id=1, folder_id=None)
        mocker.patch.object(ResourceService, "get_repository_resource", return_value=resource)
        mocker.patch.object(ResourceService, "get_resource", return_value=resource)
        mocker.patch.object(FolderService, "validate_folder_access", return_value=True)
        mocker.patch.object(FolderService, "get_folder_path", return_value="docs")
        mocker.patch.object(silo_service.SiloService, "update_resource_metadata")

        ResourceService.move_resource_to_folder(5, 1, 7, MagicMock())

        assert (repos.base / "1" / "docs" / "keep.txt").read_text() == "original 1"

    def test_media(self, mocker, repos):
        source = repos.base / "1" / "9.mp4"
        source.write_text("video")
        media = SimpleNamespace(media_id=9, file_path=str(source), folder_id=None, status="ready")
        mocker.patch.object(MediaService, "get_repository_media", return_value=media)
        mocker.patch.object(MediaService, "_validate_folder_in_repository")
        mocker.patch.object(FolderService, "get_folder_path", return_value="docs")
        mocker.patch.object(silo_service.SiloService, "update_media_metadata")

        MediaService.move_media_to_folder(1, 9, 1, 7, MagicMock())

        assert (repos.base / "1" / "docs" / "9.mp4").read_text() == "video"


@pytest.mark.parametrize("uri, folder_path", [("../2/keep.txt", None), ("keep.txt", "../2")])
def test_indexing_never_reads_a_stored_path_outside_the_repository(mocker, repos, uri, folder_path):
    resource = MagicMock(resource_id=5, uri=uri, repository_id=1, folder_id=7 if folder_path else None)
    session = MagicMock()
    session.query.return_value.filter.return_value.first.return_value = resource
    mocker.patch.object(silo_service, "SessionLocal", return_value=session)
    mocker.patch.object(silo_service, "_ensure_embedding_active")
    mocker.patch.object(FolderService, "get_folder_path", return_value=folder_path)
    extract = mocker.patch.object(silo_service.SiloService, "extract_documents_from_file")

    with pytest.raises(silo_service.ResourceIndexingError):
        silo_service.SiloService.index_resource(resource)

    extract.assert_not_called()
    assert resource.status == "error"
