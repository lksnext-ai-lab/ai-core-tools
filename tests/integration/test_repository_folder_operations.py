"""Folder rename, move and delete keep files reachable (FR-5).

Every test runs on the guarded storage of ``tests/_repository_storage.py``: nothing outside the test's
temporary directory can be moved or removed, also when the code under test is wrong.
"""

import asyncio
import errno
import os
import shutil
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from db.database import SessionLocal
from fastapi import HTTPException
from langchain_core.documents import Document
from langchain_core.embeddings import DeterministicFakeEmbedding
from models.agent import Agent
from models.conversation import Conversation
from models.embedding_service import EmbeddingService
from models.folder import Folder
from models.media import Media
from models.repository import Repository
from models.resource import Resource
from models.scheduled_task import ScheduledTask
from models.silo import Silo
from repositories.folder_repository import FolderRepository
from repositories.repository_repository import RepositoryRepository
from repositories.resource_repository import ResourceRepository
from services import folder_service, repository_storage, silo_service
from services.agent_execution_service import AgentExecutionService
from services.conversation_service import ConversationService
from services.folder_service import FolderService
from services.media_service import MediaService
from services.metadata_values_cache_service import MetadataValuesCacheService
from services.repository_service import RepositoryService
from services.resource_service import ResourceService
from services.sandbox_session_service import sandbox_session_service  # noqa: F401  its reaper starts on import
from services.scheduled_task_service import ScheduledTaskService
from services.silo_service import COLLECTION_PREFIX, SiloService
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError, OperationalError

from tests import _repository_storage as storage
from tests._repository_storage import snapshot, upload
from tests.factories import AppFactory, SiloFactory, configure_factories

db_repos = storage.db_repos  # the guarded fixture


@pytest.fixture
def vectors(mocker):
    """No embedding or vector store calls."""
    methods = ("index_resource", "delete_resource", "delete_media", "remove_collection",
               "update_resource_metadata", "update_media_metadata")
    return {name: mocker.patch.object(silo_service.SiloService, name) for name in methods}


def add_media(repos, folder=None, *, directory=None, name="5.mp4", status="ready", create_date=None):
    """A media row of the repository. Its file and audio go to ``directory`` (default: the repository root,
    where an upload stays whatever its folder is)."""
    directory = directory or repos.own
    directory.mkdir(parents=True, exist_ok=True)
    (directory / name).write_bytes(b"video")
    (directory / f"{os.path.splitext(name)[0]}_audio.wav").write_bytes(b"audio")
    media = Media(
        name="clip",
        silo_id=repos.repository.silo_id,
        repository_id=repos.repository.repository_id,
        folder_id=folder.folder_id if folder else None,
        source_type="upload",
        status=status,
        create_date=create_date or datetime.now(),
        file_path=str(directory / name),
    )
    repos.db.add(media)
    repos.db.flush()
    return media.media_id


class Tree:
    """``docs`` (document and moved media) with ``docs/2024`` (document), media uploaded to ``docs`` but
    stored at the root, a sibling ``docs2`` with a document and media, and an empty ``archive`` row."""

    def __init__(self, repos):
        docs = repos.add_folder("docs")
        sub = repos.add_folder("2024", parent=docs)
        sibling = repos.add_folder("docs2")
        archive = repos.add_folder("archive")  # a row only: its directory does not exist
        self.docs, self.sub, self.sibling, self.archive = (f.folder_id for f in (docs, sub, sibling, archive))
        self.document = repos.add_resource("a.txt", folder=docs, content=b"a").resource_id
        self.nested = repos.add_resource("b.txt", folder=sub, content=b"b").resource_id
        self.other_document = repos.add_resource("c.txt", folder=sibling, content=b"c").resource_id
        self.media = add_media(repos, docs, directory=repos.own / "docs", name="5.mp4")
        self.nested_media = add_media(repos, sub, directory=repos.own / "docs" / "2024", name="6.mp4")
        self.root_media = add_media(repos, docs, name="7.mp4")
        self.other_media = add_media(repos, sibling, directory=repos.own / "docs2", name="8.mp4")
        repos.db.commit()


def media_path(repos, media_id):
    repos.db.expire_all()
    return repos.db.get(Media, media_id).file_path


def folder_row(repos, folder_id):
    repos.db.expire_all()
    folder = repos.db.get(Folder, folder_id)
    return folder.name, folder.parent_folder_id


def state(repos, tree):
    """Everything a failed operation must leave as it was."""
    return (
        snapshot(repos, folders=True),
        [folder_row(repos, i) for i in (tree.docs, tree.sub, tree.sibling, tree.archive)],
        [media_path(repos, i) for i in (tree.media, tree.nested_media, tree.root_media, tree.other_media)],
    )


def assert_all_reachable(repos, tree, docs_dir):
    for resource_id, content in ((tree.document, b"a"), (tree.nested, b"b"), (tree.other_document, b"c")):
        path = ResourceService.get_resource_file_path(resource_id, repos.db)
        assert Path(path).read_bytes() == content
    for media_id, expected in (
        (tree.media, docs_dir / "5.mp4"),
        (tree.nested_media, docs_dir / "2024" / "6.mp4"),
        (tree.root_media, repos.own / "7.mp4"),
        (tree.other_media, repos.own / "docs2" / "8.mp4"),
    ):
        assert media_path(repos, media_id) == str(expected)
        assert expected.read_bytes() == b"video"
        assert expected.with_name(f"{expected.stem}_audio.wav").read_bytes() == b"audio"


def assert_metadata_updated(vectors, tree):
    resources = {call.args[0].resource_id for call in vectors["update_resource_metadata"].call_args_list}
    media = {call.args[0].media_id for call in vectors["update_media_metadata"].call_args_list}
    assert resources == {tree.document, tree.nested}
    assert media == {tree.media, tree.nested_media, tree.root_media}


def lock_only_once(mocker):
    """The first lock works; later ones fail as with a lost connection."""
    lock = RepositoryRepository.lock_repository
    calls = []

    def lock_once(*args, **kwargs):
        calls.append(None)
        if len(calls) > 1:
            raise OperationalError("SELECT", {}, Exception("could not connect to server"))
        lock(*args, **kwargs)

    mocker.patch.object(RepositoryRepository, "lock_repository", side_effect=lock_once)


def rename(repos, folder_id, name):
    return FolderService.update_folder(folder_id, name, repos.db)


def move(repos, folder_id, parent_id):
    return FolderService.move_folder(folder_id, parent_id, repos.db)


def folders_url(repos, folder_id):
    return (f"/internal/apps/{repos.app.app_id}/repositories/{repos.repository.repository_id}"
            f"/folders/{folder_id}")


OPERATIONS = {
    "rename": (lambda repos, tree: rename(repos, tree.docs, "papers"), ("papers",)),
    "move": (lambda repos, tree: move(repos, tree.docs, tree.archive), ("archive", "docs")),
}


@pytest.mark.parametrize("operation", list(OPERATIONS))
class TestRenameAndMove:
    def test_documents_media_and_subfolders_stay_reachable(self, db_repos, vectors, operation):
        tree = Tree(db_repos)
        run, parts = OPERATIONS[operation]

        run(db_repos, tree)

        assert_all_reachable(db_repos, tree, db_repos.own.joinpath(*parts))
        assert not (db_repos.own / "docs").exists()
        assert_metadata_updated(vectors, tree)

    @pytest.mark.parametrize("occupied", [False, True], ids=["empty", "with-files"])
    def test_an_existing_target_changes_nothing(
        self, client, db_repos, owner_headers, vectors, operation, occupied
    ):
        tree = Tree(db_repos)
        _, parts = OPERATIONS[operation]
        target = db_repos.own.joinpath(*parts)
        target.mkdir(parents=True)
        if occupied:
            (target / "theirs.txt").write_text("theirs")
        before = state(db_repos, tree)

        if operation == "rename":
            response = client.put(folders_url(db_repos, tree.docs), json={"name": "papers"}, headers=owner_headers)
        else:
            response = client.post(
                f"{folders_url(db_repos, tree.docs)}/move",
                json={"new_parent_folder_id": tree.archive}, headers=owner_headers,
            )

        assert response.status_code == 409, response.text
        assert "already exists on disk" in response.json()["detail"]
        assert state(db_repos, tree) == before
        vectors["update_resource_metadata"].assert_not_called()

    def test_a_failed_flush_changes_nothing(self, db_repos, vectors, mocker, operation):
        tree = Tree(db_repos)
        run, _ = OPERATIONS[operation]
        before = state(db_repos, tree)
        flush = mocker.patch.object(db_repos.db, "flush", side_effect=RuntimeError("db"))

        with patch.object(db_repos.db, "autoflush", False), pytest.raises(HTTPException) as exc:
            run(db_repos, tree)

        mocker.stop(flush)
        assert exc.value.status_code == 500
        assert state(db_repos, tree) == before

    def test_a_failed_rename_on_disk_changes_nothing(self, db_repos, vectors, mocker, operation):
        tree = Tree(db_repos)
        run, _ = OPERATIONS[operation]
        before = state(db_repos, tree)
        failing = mocker.patch.object(os, "rename", side_effect=OSError(errno.EIO, "disk"))

        with pytest.raises(HTTPException) as exc:
            run(db_repos, tree)

        mocker.stop(failing)
        assert exc.value.status_code == 500
        assert "disk" not in exc.value.detail
        assert state(db_repos, tree) == before

    def test_a_refused_commit_changes_nothing(self, db_repos, vectors, mocker, operation):
        tree = Tree(db_repos)
        run, _ = OPERATIONS[operation]
        before = state(db_repos, tree)
        failing = mocker.patch.object(db_repos.db, "commit", side_effect=refusal())

        with pytest.raises(HTTPException) as exc:
            run(db_repos, tree)

        mocker.stop(failing)
        assert exc.value.status_code == 500
        assert state(db_repos, tree) == before
        vectors["update_resource_metadata"].assert_not_called()

    def test_a_lost_commit_that_was_not_applied_is_undone(self, db_repos, vectors, mocker, operation):
        tree = Tree(db_repos)
        run, _ = OPERATIONS[operation]
        before = state(db_repos, tree)
        fail_first_commit(mocker, db_repos.db, apply=False)

        with pytest.raises(HTTPException) as exc:
            run(db_repos, tree)

        assert exc.value.status_code == 500
        assert state(db_repos, tree) == before

    def test_a_lost_reply_of_an_applied_commit_keeps_the_new_state(self, db_repos, vectors, mocker, operation):
        tree = Tree(db_repos)
        run, parts = OPERATIONS[operation]
        fail_first_commit(mocker, db_repos.db, apply=True)

        run(db_repos, tree)

        assert_all_reachable(db_repos, tree, db_repos.own.joinpath(*parts))
        assert_metadata_updated(vectors, tree)

    def test_an_unreadable_outcome_leaves_the_directory_where_it_is(self, db_repos, vectors, mocker, operation):
        """The commit may have been applied: moving the directory back could strand every row."""
        tree = Tree(db_repos)
        run, parts = OPERATIONS[operation]
        fail_first_commit(mocker, db_repos.db, apply=True)
        lock_only_once(mocker)

        with pytest.raises(HTTPException) as exc:
            run(db_repos, tree)

        assert exc.value.status_code == 500
        assert (db_repos.own.joinpath(*parts) / "a.txt").read_bytes() == b"a"
        assert not (db_repos.own / "docs").exists()

    def test_a_refused_commit_is_undone_even_if_the_row_cannot_be_read(
        self, db_repos, vectors, mocker, operation
    ):
        tree = Tree(db_repos)
        run, _ = OPERATIONS[operation]
        before = state(db_repos, tree)
        mocker.patch.object(db_repos.db, "commit", side_effect=refusal())
        lock_only_once(mocker)

        with pytest.raises(HTTPException) as exc:
            run(db_repos, tree)

        mocker.stopall()
        assert exc.value.status_code == 500
        assert state(db_repos, tree) == before

    def test_the_rename_on_disk_is_logged(self, db_repos, vectors, mocker, operation):
        tree = Tree(db_repos)
        run, parts = OPERATIONS[operation]
        info = mocker.patch.object(folder_service.logger, "info")

        run(db_repos, tree)

        source, target = str(db_repos.own / "docs"), str(db_repos.own.joinpath(*parts))
        messages = [call.args[0] for call in info.call_args_list]
        assert any(source in m and target in m and str(tree.docs) in m for m in messages)

    def test_a_missing_directory_of_a_folder_with_documents_is_warned(self, db_repos, vectors, mocker, operation):
        tree = Tree(db_repos)
        shutil.rmtree(db_repos.own / "docs")
        warning = mocker.patch.object(folder_service.logger, "warning")
        run, _ = OPERATIONS[operation]

        run(db_repos, tree)

        assert any(str(db_repos.own / "docs") in call.args[0] for call in warning.call_args_list)

    @pytest.mark.parametrize("status", ["pending", "downloading", "processing", "transcribing",
                                        "analyzing_video", "indexing"])
    @pytest.mark.parametrize("which", ["sub", "root"])
    def test_media_being_processed_refuses(self, db_repos, vectors, operation, status, which):
        tree = Tree(db_repos)
        media_id = tree.nested_media if which == "sub" else tree.root_media
        db_repos.db.get(Media, media_id).status = status
        db_repos.db.commit()
        run, _ = OPERATIONS[operation]
        before = state(db_repos, tree)

        with pytest.raises(HTTPException) as exc:
            run(db_repos, tree)

        assert exc.value.status_code == 409
        assert "being processed" in exc.value.detail
        assert "delete" in exc.value.detail
        assert state(db_repos, tree) == before

    def test_media_left_processing_long_ago_does_not_block(self, db_repos, vectors, operation):
        tree = Tree(db_repos)
        stuck = db_repos.db.get(Media, tree.nested_media)
        stuck.status, stuck.create_date = "transcribing", datetime.now() - timedelta(hours=13)
        db_repos.db.commit()
        run, parts = OPERATIONS[operation]

        run(db_repos, tree)

        assert_all_reachable(db_repos, tree, db_repos.own.joinpath(*parts))

    def test_media_being_processed_outside_the_folder_does_not_block(self, db_repos, vectors, operation):
        tree = Tree(db_repos)
        db_repos.db.get(Media, tree.other_media).status = "indexing"
        db_repos.db.commit()
        run, parts = OPERATIONS[operation]

        run(db_repos, tree)

        assert_all_reachable(db_repos, tree, db_repos.own.joinpath(*parts))

    def test_a_missing_source_directory_changes_the_database_only(self, db_repos, vectors, operation):
        tree = Tree(db_repos)
        shutil.rmtree(db_repos.own / "docs")
        before = snapshot(db_repos, folders=True)
        run, parts = OPERATIONS[operation]

        run(db_repos, tree)

        assert snapshot(db_repos, folders=True) == before
        assert media_path(db_repos, tree.media) == str(db_repos.own.joinpath(*parts) / "5.mp4")
        assert media_path(db_repos, tree.root_media) == str(db_repos.own / "7.mp4")

    def test_a_failed_metadata_update_does_not_stop_the_others_nor_fail(self, db_repos, vectors, operation):
        tree = Tree(db_repos)
        vectors["update_resource_metadata"].side_effect = RuntimeError("vector store down")
        vectors["update_media_metadata"].side_effect = RuntimeError("vector store down")
        run, parts = OPERATIONS[operation]

        run(db_repos, tree)

        assert_all_reachable(db_repos, tree, db_repos.own.joinpath(*parts))
        assert_metadata_updated(vectors, tree)

    def test_another_folder_stored_inside_it_is_not_moved(self, db_repos, vectors, operation):
        """An old folder named with a separator keeps its files inside the folder being moved."""
        tree = Tree(db_repos)
        legacy = db_repos.add_folder("docs/legacy")
        db_repos.add_resource("d.txt", folder=legacy, content=b"d")
        db_repos.db.commit()
        before = state(db_repos, tree)
        run, _ = OPERATIONS[operation]

        with pytest.raises(HTTPException) as exc:
            run(db_repos, tree)

        assert exc.value.status_code == 409
        assert state(db_repos, tree) == before


class TestRename:
    def test_the_same_name_does_nothing(self, db_repos, vectors):
        tree = Tree(db_repos)
        db_repos.db.get(Media, tree.media).status = "indexing"
        db_repos.db.commit()
        before = state(db_repos, tree)

        assert rename(db_repos, tree.docs, "docs").name == "docs"

        assert state(db_repos, tree) == before
        vectors["update_resource_metadata"].assert_not_called()

    def test_a_similar_folder_name_is_not_touched(self, db_repos, vectors):
        tree = Tree(db_repos)

        rename(db_repos, tree.docs, "papers")

        assert (db_repos.own / "docs2" / "c.txt").read_bytes() == b"c"
        assert media_path(db_repos, tree.other_media) == str(db_repos.own / "docs2" / "8.mp4")

    def test_a_name_with_a_separator_keeps_working(self, db_repos, vectors):
        legacy = db_repos.add_folder("HR/2024")
        resource_id = db_repos.add_resource("a.txt", folder=legacy, content=b"a").resource_id
        folder_id = legacy.folder_id
        db_repos.db.commit()

        rename(db_repos, folder_id, "payroll")

        path = ResourceService.get_resource_file_path(resource_id, db_repos.db)
        assert path == str(db_repos.own / "payroll" / "a.txt")
        assert Path(path).read_bytes() == b"a"

    @pytest.mark.parametrize("unsafe", ["..", ".", "../2", "/", "a/.."])
    def test_an_unsafe_old_name_changes_only_the_name(self, db_repos, vectors, unsafe):
        folder_id = db_repos.add_folder(unsafe).folder_id
        db_repos.db.commit()
        before = snapshot(db_repos, folders=True)

        rename(db_repos, folder_id, "safe")

        assert folder_row(db_repos, folder_id) == ("safe", None)
        assert snapshot(db_repos, folders=True) == before

    def test_an_unsafe_old_name_does_not_adopt_an_existing_directory(self, db_repos, vectors):
        folder_id = db_repos.add_folder("..").folder_id
        db_repos.db.commit()

        with pytest.raises(HTTPException) as exc:
            rename(db_repos, folder_id, "docs")

        assert exc.value.status_code == 409
        assert folder_row(db_repos, folder_id) == ("..", None)

    def test_a_name_too_long_for_the_disk_is_refused(self, db_repos, vectors):
        tree = Tree(db_repos)
        before = state(db_repos, tree)

        with pytest.raises(HTTPException) as exc:
            rename(db_repos, tree.docs, "ñ" * 200)

        assert exc.value.status_code == 400
        assert state(db_repos, tree) == before

    @pytest.mark.parametrize("name", ["a" * 256, "ñ" * 128])
    def test_a_too_long_name_is_refused_without_a_directory_too(self, db_repos, vectors, name):
        folder_id = db_repos.add_folder("empty").folder_id
        db_repos.db.commit()

        for change in (
            lambda: rename(db_repos, folder_id, name),
            lambda: FolderService.create_folder(db_repos.repository.repository_id, name, None, db_repos.db),
        ):
            with pytest.raises(HTTPException) as exc:
                change()
            assert (exc.value.status_code, exc.value.detail) == (400, "The folder name is too long")


def test_move_into_a_folder_without_a_directory_leaves_none_behind_on_failure(db_repos, vectors, mocker):
    tree = Tree(db_repos)
    deeper = db_repos.add_folder("deeper", parent=db_repos.db.get(Folder, tree.archive)).folder_id
    db_repos.db.commit()
    before = state(db_repos, tree)
    mocker.patch.object(os, "rename", side_effect=OSError(errno.EIO, "disk"))

    with pytest.raises(HTTPException):
        move(db_repos, tree.docs, deeper)

    assert state(db_repos, tree) == before
    assert not (db_repos.own / "archive").exists()


@pytest.mark.parametrize("operation", ["move-folder", "move-media"])
def test_a_media_path_too_long_for_the_database_is_refused(db_repos, vectors, operation):
    tree = Tree(db_repos)
    outer = db_repos.add_folder("p" * 250)
    inner = db_repos.add_folder("q" * 200, parent=outer).folder_id
    db_repos.db.commit()
    before = state(db_repos, tree)

    with pytest.raises(HTTPException) as exc:
        if operation == "move-folder":
            move(db_repos, tree.docs, inner)
        else:
            MediaService.move_media_to_folder(
                db_repos.app.app_id, tree.media, db_repos.repository.repository_id, inner, db_repos.db
            )

    assert exc.value.status_code == 400
    if operation == "move-folder":
        assert state(db_repos, tree) == before
    else:
        assert snapshot(db_repos) == {name: value for name, value in before[0].items() if value is not None}
        assert state(db_repos, tree)[1:] == before[1:]


class TestMoveMedia:
    def move_media(self, repos, media_id, folder_id):
        return MediaService.move_media_to_folder(
            repos.app.app_id, media_id, repos.repository.repository_id, folder_id, repos.db
        )

    @pytest.mark.parametrize("status", ["pending", "downloading", "processing", "transcribing",
                                        "analyzing_video", "indexing"])
    def test_refused_while_processing(self, db_repos, vectors, status):
        tree = Tree(db_repos)
        db_repos.db.get(Media, tree.media).status = status
        db_repos.db.commit()
        before = state(db_repos, tree)

        with pytest.raises(HTTPException) as exc:
            self.move_media(db_repos, tree.media, tree.sibling)

        assert exc.value.status_code == 409
        assert state(db_repos, tree) == before

    @pytest.mark.parametrize(
        "status, age", [("ready", 0), ("error", 0), ("processing", 13)], ids=["ready", "error", "stuck"]
    )
    def test_allowed_when_finished_or_stuck(self, db_repos, vectors, status, age):
        tree = Tree(db_repos)
        media = db_repos.db.get(Media, tree.media)
        media.status, media.create_date = status, datetime.now() - timedelta(hours=age)
        db_repos.db.commit()

        self.move_media(db_repos, tree.media, tree.sibling)

        assert media_path(db_repos, tree.media) == str(db_repos.own / "docs2" / "5.mp4")


@pytest.fixture
def lock_holder(db_repos, monkeypatch):
    """Call it to take the repository's lock in another session and keep it until the test ends."""
    from services import repository_storage

    monkeypatch.setattr(repository_storage, "LOCK_TIMEOUT_SECONDS", 1)
    holder = SessionLocal()
    repository_id = db_repos.repository.repository_id

    def hold():
        RepositoryRepository.lock_repository(holder, repository_id, timeout_seconds=5)

    yield hold
    holder.rollback()
    holder.close()


def delete(repos, folder_id):
    FolderService.delete_folder(folder_id, repos.db)


def folder_exists(repos, folder_id):
    repos.db.expire_all()
    return repos.db.get(Folder, folder_id) is not None


class Nested:
    """``HR`` with a document, and another folder whose old name puts it in ``HR/2024``."""

    def __init__(self, repos, *, subfolder=False):
        hr = repos.add_folder("HR")
        self.hr = hr.folder_id
        self.document = repos.add_resource("a.txt", folder=hr, content=b"a").resource_id
        self.sub = self.sub_document = None
        if subfolder:  # a second row for the same directory, under HR
            sub = repos.add_folder("2024", parent=hr)
            self.sub = sub.folder_id
            self.sub_document = repos.add_resource("s.txt", folder=sub, content=b"s").resource_id
        legacy = repos.add_folder("HR/2024")
        self.legacy = legacy.folder_id
        self.legacy_document = repos.add_resource("d.txt", folder=legacy, content=b"d").resource_id
        repos.db.commit()


def content_of(repos, resource_id):
    return Path(ResourceService.get_resource_file_path(resource_id, repos.db)).read_bytes()


class TestDeleteSharedDirectory:
    @pytest.mark.parametrize("subfolder", [False, True], ids=["no-subfolder", "same-as-a-subfolder"])
    def test_a_folder_stored_inside_refuses_before_anything_is_removed(self, db_repos, vectors, subfolder):
        nested = Nested(db_repos, subfolder=subfolder)
        before = snapshot(db_repos, folders=True)

        with pytest.raises(HTTPException) as exc:
            delete(db_repos, nested.hr)

        assert exc.value.status_code == 409
        assert snapshot(db_repos, folders=True) == before
        assert folder_exists(db_repos, nested.hr) and folder_exists(db_repos, nested.legacy)
        assert content_of(db_repos, nested.document) == b"a"
        vectors["delete_resource"].assert_not_called()

    def test_the_folder_stored_inside_can_be_deleted_first(self, db_repos, vectors):
        nested = Nested(db_repos, subfolder=True)

        delete(db_repos, nested.legacy)  # shares its directory with HR's subfolder

        assert not folder_exists(db_repos, nested.legacy)
        assert not (db_repos.own / "HR" / "2024" / "d.txt").exists()
        assert content_of(db_repos, nested.sub_document) == b"s"

        delete(db_repos, nested.hr)

        assert not folder_exists(db_repos, nested.hr)
        assert not (db_repos.own / "HR").exists()

    def test_an_empty_duplicate_is_deleted_and_the_directory_stays(self, db_repos, vectors):
        first = db_repos.add_folder("papers")
        resource_id = db_repos.add_resource("a.txt", folder=first, content=b"a").resource_id
        duplicate = db_repos.add_folder("papers").folder_id
        (db_repos.own / "papers" / "untracked.txt").write_text("u")
        db_repos.db.commit()
        before = snapshot(db_repos, folders=True)

        delete(db_repos, duplicate)

        assert not folder_exists(db_repos, duplicate)
        assert snapshot(db_repos, folders=True) == before
        assert content_of(db_repos, resource_id) == b"a"

    def test_an_empty_duplicate_of_a_folder_with_subfolders_is_deleted(self, db_repos, vectors):
        first = db_repos.add_folder("papers")
        sub = db_repos.add_folder("old", parent=first)
        resource_id = db_repos.add_resource("a.txt", folder=sub, content=b"a").resource_id
        duplicate = db_repos.add_folder("papers").folder_id
        db_repos.db.commit()
        before = snapshot(db_repos, folders=True)

        delete(db_repos, duplicate)

        assert not folder_exists(db_repos, duplicate)
        assert snapshot(db_repos, folders=True) == before
        assert content_of(db_repos, resource_id) == b"a"

    def test_a_duplicate_with_documents_removes_only_its_own_files(self, db_repos, vectors):
        first, second = db_repos.add_folder("papers"), db_repos.add_folder("papers")
        kept = db_repos.add_resource("a.txt", folder=first, content=b"a").resource_id
        db_repos.add_resource("b.txt", folder=second, content=b"b")
        duplicate = second.folder_id
        db_repos.db.commit()

        delete(db_repos, duplicate)

        assert content_of(db_repos, kept) == b"a"
        assert not (db_repos.own / "papers" / "b.txt").exists()

    def test_a_folder_that_appears_inside_while_documents_are_removed_refuses(self, db_repos, vectors, mocker):
        tree = Tree(db_repos)
        before = snapshot(db_repos, folders=True)

        def appear(*_args):
            db_repos.add_folder("docs/legacy")
            db_repos.db.commit()

        mocker.patch.object(FolderService, "_delete_all_resources_in_folder", side_effect=appear)

        with pytest.raises(HTTPException) as exc:
            delete(db_repos, tree.docs)

        assert exc.value.status_code == 409
        assert snapshot(db_repos, folders=True) == before
        assert folder_exists(db_repos, tree.docs)


class TestDeleteFolderOrder:
    def test_removes_the_rows_and_the_directory(self, db_repos, vectors):
        tree = Tree(db_repos)
        (db_repos.own / "docs" / "inner.txt").unlink()  # it has no row, so it would stay

        delete(db_repos, tree.docs)

        assert not folder_exists(db_repos, tree.docs) and not folder_exists(db_repos, tree.sub)
        assert not (db_repos.own / "docs").exists()
        assert (db_repos.own / "docs2" / "c.txt").read_bytes() == b"c"

    def test_a_refused_commit_keeps_rows_and_files(self, db_repos, vectors, mocker):
        tree = Tree(db_repos)
        mocker.patch.object(FolderService, "_delete_all_resources_in_folder")
        mocker.patch.object(FolderService, "_content_ids", return_value=([], []))  # as if they were deleted
        before = state(db_repos, tree)
        failing = mocker.patch.object(db_repos.db, "commit", side_effect=[None, refusal()])

        with pytest.raises(HTTPException) as exc:
            delete(db_repos, tree.docs)

        mocker.stop(failing)
        assert exc.value.status_code == 500
        assert state(db_repos, tree) == before

    def test_a_directory_taken_by_a_new_folder_before_its_removal_stays(self, db_repos, vectors, mocker):
        tree = Tree(db_repos)
        remove = FolderService._delete_folder_from_filesystem

        def taken_first(*args):
            db_repos.add_folder("docs")
            db_repos.db.commit()
            remove(*args)

        mocker.patch.object(FolderService, "_delete_folder_from_filesystem", side_effect=taken_first)

        delete(db_repos, tree.docs)

        assert (db_repos.own / "docs").is_dir()  # its documents and media are gone, the directory is not


    def test_a_directory_with_media_of_another_folder_stays(self, db_repos, vectors):
        """An older version renamed only the row of ``docs``: its video stayed there, and a new ``docs`` came."""
        tree = Tree(db_repos)
        db_repos.db.get(Folder, tree.docs).name = "papers"
        db_repos.db.flush()
        new = db_repos.add_folder("docs").folder_id
        db_repos.db.commit()

        delete(db_repos, new)

        assert not folder_exists(db_repos, new) and folder_exists(db_repos, tree.docs)
        assert (db_repos.own / "docs" / "5.mp4").exists()

    def test_documents_of_a_folder_renamed_by_an_older_version_stay(self, db_repos, vectors):
        """Only its row was renamed, so they are still in ``docs``, which a new folder then took."""
        tree = Tree(db_repos)
        for media in db_repos.db.scalars(select(Media)).all():
            db_repos.db.delete(media)
        db_repos.db.get(Folder, tree.docs).name = "papers"
        db_repos.db.flush()
        new = db_repos.add_folder("docs").folder_id
        db_repos.db.commit()
        (db_repos.own / "docs" / "empty").mkdir()
        files = {path for path in (db_repos.own / "docs").rglob("*") if path.is_file()}

        delete(db_repos, new)

        assert files and all(path.exists() for path in files)
        assert not (db_repos.own / "docs" / "empty").exists()


class TestDeleteFolder:
    @pytest.mark.parametrize("busy_from", ["the-start", "after-the-documents"])
    def test_a_busy_repository_answers_409(
        self, client, db_repos, owner_headers, vectors, lock_holder, mocker, busy_from
    ):
        tree = Tree(db_repos)
        if busy_from == "the-start":
            lock_holder()
        if busy_from == "after-the-documents":  # the directory and the folder row are removed under it too
            lock = RepositoryRepository.lock_repository
            calls = []

            def busy_the_second_time(*args, **kwargs):
                calls.append(None)
                if len(calls) > 1:
                    raise repository_storage.RepositoryBusyError()
                lock(*args, **kwargs)

            mocker.patch.object(RepositoryRepository, "lock_repository", side_effect=busy_the_second_time)
            mocker.patch.object(FolderService, "_delete_all_resources_in_folder")
        before = state(db_repos, tree)

        response = client.delete(folders_url(db_repos, tree.docs), headers=owner_headers)

        assert response.status_code == 409, response.text
        assert "busy" in response.json()["detail"]
        assert state(db_repos, tree) == before


class TestDeleteRepository:
    @pytest.mark.parametrize("route", ["internal", "public", "app"])
    def test_a_busy_repository_answers_409(
        self, client, db_repos, owner_headers, fake_api_key, vectors, lock_holder, route
    ):
        # No resources: nothing but the repository's own deletion reaches the lock.
        app_id, repository_id = db_repos.app.app_id, db_repos.repository.repository_id
        url, headers = {
            "internal": (f"/internal/apps/{app_id}/repositories/{repository_id}", owner_headers),
            "public": (f"/public/v1/app/{app_id}/repositories/{repository_id}", {"X-API-KEY": fake_api_key.key}),
            "app": (f"/internal/apps/{app_id}", owner_headers),
        }[route]
        db_repos.db.commit()
        lock_holder()
        before = snapshot(db_repos, folders=True)

        response = client.delete(url, headers=headers)

        assert response.status_code == 409, response.text
        assert "busy" in response.json()["detail"]
        assert snapshot(db_repos, folders=True) == before
        assert db_repos.db.get(Repository, repository_id) is not None
        vectors["remove_collection"].assert_not_called()

    def test_a_failed_deletion_is_not_reported_as_success(self, client, db_repos, owner_headers, mocker):
        mocker.patch.object(RepositoryService, "delete_repository", side_effect=RuntimeError("secret"))
        db_repos.db.commit()

        response = client.delete(
            f"/internal/apps/{db_repos.app.app_id}/repositories/{db_repos.repository.repository_id}",
            headers=owner_headers,
        )

        assert response.status_code == 500, response.text
        assert "secret" not in response.text

    def test_a_busy_repository_stops_the_app_deletion_before_anything_is_removed(
        self, client, db_repos, owner_headers, fake_agent, vectors, lock_holder
    ):
        app_id, agent_id = db_repos.app.app_id, fake_agent.agent_id
        db_repos.db.commit()
        lock_holder()

        response = client.delete(f"/internal/apps/{app_id}", headers=owner_headers)

        assert response.status_code == 409, response.text
        db_repos.db.expire_all()
        assert db_repos.db.get(Agent, agent_id) is not None

    def test_removes_rows_and_directory(self, db_repos, vectors):
        db_repos.allow_repository_delete()
        tree = Tree(db_repos)
        repository_id = db_repos.repository.repository_id
        others = snapshot(db_repos, db_repos.other, folders=True)

        RepositoryService.delete_repository(db_repos.db.get(Repository, repository_id), db_repos.db)

        db_repos.db.expire_all()
        assert db_repos.db.get(Repository, repository_id) is None
        assert db_repos.db.get(Resource, tree.document) is None
        assert db_repos.db.get(Media, tree.media) is None
        assert db_repos.db.get(Folder, tree.sub) is None
        assert not db_repos.own.exists()
        assert snapshot(db_repos, db_repos.other, folders=True) == others

    def test_a_failed_commit_keeps_the_files(self, db_repos, vectors, mocker):
        db_repos.allow_repository_delete()
        Tree(db_repos)
        repository = db_repos.db.get(Repository, db_repos.repository.repository_id)
        before = snapshot(db_repos, folders=True)
        mocker.patch.object(db_repos.db, "commit", side_effect=[None, None, refusal()])

        with pytest.raises(IntegrityError):
            RepositoryService.delete_repository(repository, db_repos.db)

        assert snapshot(db_repos, folders=True) == before


# ----- committed rows: real transactions and a real vector store -----


@pytest.fixture
def committed(test_engine, tmp_path):
    """Guarded storage for one repository with committed rows and a PGVector silo, removed afterwards."""
    session = SessionLocal()
    configure_factories(session)
    app = AppFactory()
    service = EmbeddingService(
        name="Folder Test Embeddings", provider="OpenAI",
        api_key="sk-test-fake",  # pragma: allowlist secret
        app_id=app.app_id,
    )
    session.add(service)
    session.flush()
    silo = SiloFactory(app=app, embedding_service_id=service.service_id, vector_db_type="PGVECTOR")
    repository = Repository(name="repo", app_id=app.app_id, silo_id=silo.silo_id, type="repo", status="active")
    session.add(repository)
    session.commit()
    repository_id, silo_id, owner = repository.repository_id, silo.silo_id, app.owner
    service_id = service.service_id
    with patch(
        "tools.vector_stores.pgvector_store.get_embeddings_model",
        return_value=DeterministicFakeEmbedding(size=16),
    ):
        try:
            with storage.guarded_storage(tmp_path, repository_id, repository_id + 1_000_000) as repos:
                repos.db, repos.silo_id = session, silo_id
                yield repos
        finally:
            session.rollback()
            if session.get(Silo, silo_id):
                silo_service._get_vector_store(session.get(Silo, silo_id)).delete_collection(
                    COLLECTION_PREFIX + str(silo_id), session.get(EmbeddingService, service_id)
                )
            session.query(Resource).filter(Resource.repository_id == repository_id).delete()
            session.query(Media).filter(Media.repository_id == repository_id).delete()
            session.query(Folder).filter(Folder.repository_id == repository_id).delete()
            session.query(Repository).filter(Repository.repository_id == repository_id).delete()
            session.query(Silo).filter(Silo.silo_id == silo_id).delete()
            session.query(EmbeddingService).filter(EmbeddingService.service_id == service_id).delete()
            session.delete(app)
            session.delete(owner)
            session.commit()
            session.close()


def chunk_metadata(db, silo_id):
    statement = text(
        "SELECT e.document, e.cmetadata FROM langchain_pg_embedding e "
        "JOIN langchain_pg_collection c ON c.uuid = e.collection_id WHERE c.name = :name"
    )
    rows = db.execute(statement, {"name": COLLECTION_PREFIX + str(silo_id)}).all()
    db.commit()
    return {document: metadata for document, metadata in rows}


@pytest.mark.parametrize("operation", ["rename", "move"])
def test_search_metadata_shows_the_new_path_and_keeps_the_rest(committed, operation):
    db = committed.db
    docs = Folder(name="docs", repository_id=committed.own_id)
    archive = Folder(name="archive", repository_id=committed.own_id)
    db.add_all([docs, archive])
    db.flush()
    resource = Resource(name="a", uri="a.pdf", repository_id=committed.own_id, folder_id=docs.folder_id)
    (committed.own / "docs" / "a.pdf").write_text("a")
    (committed.own / "docs" / "5.mp4").write_text("video")
    media = Media(
        name="clip", silo_id=committed.silo_id, repository_id=committed.own_id, folder_id=docs.folder_id,
        source_type="upload", status="ready", file_path=str(committed.own / "docs" / "5.mp4"),
    )
    db.add_all([resource, media])
    db.commit()
    resource_id, media_id, docs_id, archive_id = resource.resource_id, media.media_id, docs.folder_id, archive.folder_id
    store = silo_service._get_vector_store(db.get(Silo, committed.silo_id))
    service = db.get(Silo, committed.silo_id).embedding_service
    store.index_documents(COLLECTION_PREFIX + str(committed.silo_id), [
        Document(page_content="document chunk", metadata={
            "resource_id": resource_id, "folder_id": docs_id, "folder_path": "docs", "page": 3,
            "ref": f"{committed.own_id}/docs/a.pdf", "source": str(committed.own / "docs" / "a.pdf"),
            "file_path": str(committed.own / "docs" / "a.pdf"),  # as PyMuPDF writes it
        }),
        Document(page_content="chunk without file_path", metadata={"resource_id": resource_id, "page": 1}),
        Document(page_content="media chunk", metadata={
            "media_id": media_id, "content_type": "media_chunk", "folder_id": docs_id, "folder_path": "docs",
            "start_time": 4, "ref": f"{committed.own_id}/docs/{media_id}.mp4",
            "source": str(committed.own / "docs" / "5.mp4"),
        }),
    ], service)
    db.commit()

    with patch.object(MetadataValuesCacheService, "invalidate") as invalidate:
        if operation == "rename":
            FolderService.update_folder(docs_id, "papers", db)
            folder_path = "papers"
        else:
            FolderService.move_folder(docs_id, archive_id, db)
            folder_path = "archive/docs"

    assert [c.args[0] for c in invalidate.call_args_list] == [committed.silo_id] * 2  # the document and the media

    chunks = chunk_metadata(db, committed.silo_id)
    directory = committed.own / folder_path
    document, clip = chunks["document chunk"], chunks["media chunk"]
    assert (document["folder_path"], clip["folder_path"]) == (folder_path, folder_path)
    assert document["ref"] == f"{committed.own_id}/{folder_path}/a.pdf"
    assert document["file_path"] == str(directory / "a.pdf")
    assert "file_path" not in chunks["chunk without file_path"] and "file_path" not in clip
    assert clip["ref"] == f"{committed.own_id}/{folder_path}/{media_id}.mp4"
    assert (document["source"], clip["source"]) == (str(directory / "a.pdf"), str(directory / "5.mp4"))
    assert (document["page"], clip["start_time"]) == (3, 4)


def test_two_renames_to_one_name_leave_one_folder_moved(committed):
    db = committed.db
    folders = [Folder(name=name, repository_id=committed.own_id) for name in ("a", "b")]
    db.add_all(folders)
    db.commit()
    ids = [folder.folder_id for folder in folders]
    for name in ("a", "b"):
        (committed.own / name).mkdir()
        (committed.own / name / "x.txt").write_text(name)

    def renaming(folder_id):
        def call():
            session = SessionLocal()
            try:
                FolderService.update_folder(folder_id, "same", session)
                return 200
            except HTTPException as exc:
                return exc.status_code
            finally:
                session.close()

        return call

    with patch.object(SiloService, "update_resource_metadata"):
        results = committed.run_in_threads(*[renaming(folder_id) for folder_id in ids])

    assert sorted(results) == [200, 409]
    db.expire_all()
    names = sorted(db.scalars(select(Folder.name).where(Folder.folder_id.in_(ids))))
    loser = "a" if "a" in names else "b"
    assert names == sorted([loser, "same"])
    assert (committed.own / loser / "x.txt").read_text() == loser
    assert (committed.own / "same" / "x.txt").read_text() == ("b" if loser == "a" else "a")


def in_own_session(operation):
    """Run ``operation(session)`` and return 200, or the status of its HTTPException."""

    def call():
        session = SessionLocal()
        try:
            operation(session)
            return 200
        except HTTPException as exc:
            return exc.status_code
        finally:
            session.close()

    return call


def test_a_create_waits_for_a_rename_to_the_same_name(committed, mocker):
    db = committed.db
    docs = Folder(name="docs", repository_id=committed.own_id)
    db.add(docs)
    db.commit()
    docs_id, repository_id = docs.folder_id, committed.own_id
    (committed.own / "docs" / "x.txt").write_text("x")
    renaming = threading.Event()
    real_rename = os.rename

    def slow_rename(source, target):
        renaming.set()
        time.sleep(0.5)
        real_rename(source, target)

    mocker.patch.object(os, "rename", side_effect=slow_rename)

    def create(session):
        assert renaming.wait(10)
        FolderService.create_folder(repository_id, "papers", None, session)

    with patch.object(SiloService, "update_resource_metadata"):
        results = committed.run_in_threads(
            in_own_session(lambda session: FolderService.update_folder(docs_id, "papers", session)),
            in_own_session(create),
        )

    assert results == [200, 409]
    db.expire_all()
    assert list(db.scalars(select(Folder.name).where(Folder.repository_id == repository_id))) == ["papers"]


def test_two_creates_of_one_name_leave_one_row(committed, mocker):
    repository_id = committed.own_id
    check = FolderRepository.check_name_conflict

    def slow_check(*args, **kwargs):
        taken = check(*args, **kwargs)
        time.sleep(0.5)
        return taken

    mocker.patch.object(FolderRepository, "check_name_conflict", side_effect=slow_check)
    create = in_own_session(lambda session: FolderService.create_folder(repository_id, "same", None, session))

    results = committed.run_in_threads(create, create)

    assert sorted(results) == [200, 409]
    names = list(committed.db.scalars(select(Folder.name).where(Folder.repository_id == repository_id)))
    assert names == ["same"]


def test_a_create_in_a_busy_repository_answers_409(client, db_repos, owner_headers, lock_holder):
    db_repos.db.commit()
    lock_holder()
    url = f"/internal/apps/{db_repos.app.app_id}/repositories/{db_repos.repository.repository_id}/folders/"

    response = client.post(url, json={"name": "new"}, headers=owner_headers)

    assert response.status_code == 409, response.text
    assert "busy" in response.json()["detail"]


# ----- the temporary repository of a conversation is busy -----


def temporary_media(repos, agent, **owner):
    """A conversation of ``agent`` whose temporary repository is the repository under test."""
    session_id = f"conv_{agent.agent_id}_busy"
    conversation = Conversation(agent_id=agent.agent_id, session_id=session_id, **owner)
    repos.repository.name = f"_playground_{agent.agent_id}_{session_id}"
    repos.db.add(conversation)
    repos.db.commit()
    return conversation.conversation_id


def busy_for(mocker, attempts):
    """The repository answers busy to the first ``attempts`` lock requests."""
    lock = RepositoryRepository.lock_repository
    calls = []

    def maybe_busy(*args, **kwargs):
        calls.append(None)
        if len(calls) <= attempts:
            raise repository_storage.RepositoryBusyError()
        lock(*args, **kwargs)

    mocker.patch.object(RepositoryRepository, "lock_repository", side_effect=maybe_busy)


def still_there(repos, conversation_id, repository_id):
    repos.db.expire_all()
    return (repos.db.get(Conversation, conversation_id) is not None,
            repos.db.get(Repository, repository_id) is not None)


class TestBusyTemporaryRepository:
    @pytest.mark.parametrize("path", ["delete", "reset"])
    def test_an_interactive_deletion_answers_409_and_keeps_everything(
        self, db_repos, fake_agent, fake_user, vectors, mocker, path
    ):
        db_repos.allow_repository_delete()
        conversation_id = temporary_media(db_repos, fake_agent, user_id=fake_user.user_id)
        repository_id, agent_id = db_repos.repository.repository_id, fake_agent.agent_id
        context = {"user_id": fake_user.user_id, "oauth": True, "app_id": db_repos.app.app_id,
                   "conversation_id": conversation_id}
        busy_for(mocker, 100)
        mocker.patch.object(ConversationService, "delete_thread_history")
        if path == "delete":
            deletion = ConversationService.delete_conversation(db_repos.db, conversation_id, context)
        else:
            deletion = AgentExecutionService().reset_agent_conversation(agent_id, context, db_repos.db)

        with pytest.raises(HTTPException) as exc:
            asyncio.run(deletion)

        assert exc.value.status_code == 409
        assert still_there(db_repos, conversation_id, repository_id) == (True, True)

    def test_deleting_the_agent_tries_again_after_the_commit(
        self, client, db_repos, owner_headers, fake_agent, fake_user, vectors, mocker
    ):
        db_repos.allow_repository_delete()
        conversation_id = temporary_media(db_repos, fake_agent, user_id=fake_user.user_id)
        repository_id = db_repos.repository.repository_id
        url = f"/internal/apps/{db_repos.app.app_id}/agents/{fake_agent.agent_id}"
        busy_for(mocker, 1)

        response = client.delete(url, headers=owner_headers)

        assert response.status_code == 200, response.text
        assert still_there(db_repos, conversation_id, repository_id) == (False, False)

    async def test_deleting_a_scheduled_task_tries_again_after_the_commit(
        self, db_repos, fake_agent, fake_user, vectors, mocker
    ):
        db_repos.allow_repository_delete()
        task = ScheduledTask(
            name="t", agent_id=fake_agent.agent_id, app_id=db_repos.app.app_id, created_by=fake_user.user_id,
            orchestrator_schedule_name="scheduled-task-busy", cron_expression="0 0 * * *",
        )
        db_repos.db.add(task)
        db_repos.db.flush()
        task_id = task.id
        conversation_id = temporary_media(db_repos, fake_agent, scheduled_task_id=task_id)
        repository_id = db_repos.repository.repository_id
        busy_for(mocker, 1)
        mocker.patch.object(ConversationService, "delete_thread_history")

        await ScheduledTaskService(db_repos.db).delete(task_id, db_repos.app.app_id)

        assert still_there(db_repos, conversation_id, repository_id) == (False, False)


def test_an_upload_waits_for_a_rename_and_goes_to_the_new_directory(committed, mocker):
    db = committed.db
    folder = Folder(name="docs", repository_id=committed.own_id)
    db.add(folder)
    db.commit()
    folder_id = folder.folder_id
    mocker.patch.object(SiloService, "index_resource")
    renaming = os.rename
    renaming_started = threading.Event()

    def upload_during_the_rename():
        session = SessionLocal()
        try:
            created, failed = ResourceService.create_multiple_resources(
                [upload("new.txt", b"new")], committed.own_id, session, folder_id=folder_id
            )
            assert failed == []
            return created[0].uri
        finally:
            session.close()

    def rename_folder():
        session = SessionLocal()
        try:
            FolderService.update_folder(folder_id, "papers", session)
        finally:
            session.close()

    def slow_rename(source, target):
        renaming_started.set()
        time.sleep(1)  # the upload is waiting for the lock meanwhile
        renaming(source, target)

    mocker.patch.object(os, "rename", side_effect=slow_rename)

    def upload_later():
        assert renaming_started.wait(10)
        return upload_during_the_rename()

    committed.run_in_threads(rename_folder, upload_later)

    assert (committed.own / "papers" / "new.txt").read_bytes() == b"new"
    assert not (committed.own / "docs").exists()


def test_a_repository_deletion_waits_for_an_upload_and_deletes_it_too(committed, mocker):
    mocker.patch.object(SiloService, "index_resource")
    mocker.patch.object(SiloService, "remove_collection")
    committed.allow_repository_delete()
    commit = ResourceRepository.commit
    uploading = threading.Event()

    def slow_commit(db):
        uploading.set()
        time.sleep(1)  # the deletion is waiting for the lock meanwhile
        commit(db)

    mocker.patch.object(ResourceRepository, "commit", side_effect=slow_commit)

    def upload_one():
        session = SessionLocal()
        try:
            return ResourceService.create_multiple_resources(
                [upload("new.txt", b"new")], committed.own_id, session
            )
        finally:
            session.close()

    def delete():
        assert uploading.wait(10)
        session = SessionLocal()
        try:
            RepositoryService.delete_repository(session.get(Repository, committed.own_id), session)
        finally:
            session.close()

    committed.run_in_threads(upload_one, delete)

    committed.db.expire_all()
    assert committed.db.get(Repository, committed.own_id) is None
    assert committed.db.scalars(select(Resource).where(Resource.repository_id == committed.own_id)).all() == []
    assert not committed.own.exists()


# ----- helpers -----


class _UniqueViolation(Exception):
    pgcode = "23505"


def refusal():
    """A commit the server definitely did not apply."""
    return IntegrityError("COMMIT", {}, _UniqueViolation("duplicate key"))


def fail_first_commit(mocker, db, *, apply):
    """The connection drops during the first commit, after (``apply``) or before the server applied it."""
    commit = db.commit
    calls = []

    def lose_the_connection():
        calls.append(None)
        if len(calls) > 1:
            return commit()
        if apply:
            commit()
        else:
            db.rollback()
        raise OperationalError("COMMIT", {}, Exception("server closed the connection unexpectedly"))

    mocker.patch.object(db, "commit", side_effect=lose_the_connection)
