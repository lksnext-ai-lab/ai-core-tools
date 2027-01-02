"""Deleted content is no longer searchable (FR-23).

Most tests use committed rows and the real PGVector store, with fake embedding, transcription and audio
extraction. Every test runs on the guarded storage of ``tests/_repository_storage.py``.
"""

import asyncio
import contextlib
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from db.database import SessionLocal
from fastapi import HTTPException
from langchain_core.embeddings import Embeddings
from models.ai_service import AIService
from models.app import App
from models.embedding_service import EmbeddingService
from models.folder import Folder
from models.media import Media
from models.repository import PLAYGROUND_MEDIA_REPO_TYPE, Repository
from models.resource import Resource
from models.silo import Silo, SiloType
from repositories.repository_repository import RepositoryRepository
from repositories.silo_repository import SiloRepository
from services import file_cleanup_worker, folder_service, repository_storage, silo_service
from services.app_service import AppService
from services.folder_service import (
    CONTENT_ADDED_MSG,
    CONTENT_NOT_DELETED_MSG,
    FolderService,
)
from services.media_service import DELETE_FAILED_MSG as MEDIA_DELETE_FAILED_MSG
from services.media_service import MediaService
from services.playground_media_service import PlaygroundMediaService
from services.repository_service import CONTENT_REMOVED_MSG, RepositoryService
from services.resource_service import DELETE_FAILED_MSG, ResourceService
from services.silo_service import COLLECTION_PREFIX, SiloService
from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import DBAPIError
from tasks import media_tasks
from tools.vector_stores.pgvector_store import PGVectorStore
from tools.vector_stores.qdrant_store import QdrantStore
from utils.error_handlers import ConflictError

from tests import _repository_storage as storage
from tests._repository_storage import snapshot
from tests.factories import (
    AIServiceFactory,
    AppFactory,
    EmbeddingServiceFactory,
    SiloFactory,
    configure_factories,
)

db_repos = storage.db_repos  # the guarded fixture

STORE_DOWN = ConnectionError("the vector store is down")


class HookedEmbeddings(Embeddings):
    """A fake provider that can run a callback in the middle of one of its indexing calls."""

    def __init__(self):
        self.calls = 0
        self.hooks = {}  # indexing call number (from 1) -> callback

    def after(self, calls, callback):
        self.hooks[self.calls + calls] = callback

    def embed_documents(self, texts):
        self.calls += 1
        callback = self.hooks.pop(self.calls, None)
        if callback:
            callback()
        return [[1.0, 0.0, 0.0] for _ in texts]

    def embed_query(self, _text):
        return [1.0, 0.0, 0.0]


@pytest.fixture
def live(test_engine, tmp_path, mocker):
    """A committed repository with a PGVector silo, and a media pipeline whose providers are fake."""
    session = SessionLocal()
    configure_factories(session)
    app = AppFactory()
    embedding = EmbeddingServiceFactory(app=app)
    transcription = AIServiceFactory(app=app)
    silo = SiloFactory(
        app=app,
        embedding_service_id=embedding.service_id,
        transcription_service_id=transcription.service_id,
        silo_type=SiloType.REPO.value,
    )
    repository = Repository(name="repo", app_id=app.app_id, silo_id=silo.silo_id, type="repo", status="active")
    session.add(repository)
    session.commit()
    ids = SimpleNamespace(
        app=app.app_id, owner=app.owner, embedding=embedding.service_id, transcription=transcription.service_id,
        silo=silo.silo_id, repository=repository.repository_id,
    )

    embeddings = HookedEmbeddings()
    mocker.patch("tools.vector_stores.pgvector_store.get_embeddings_model", return_value=embeddings)
    mocker.patch.object(media_tasks, "_has_audio_stream", return_value=True)
    mocker.patch.object(media_tasks, "_has_video_stream", return_value=False)

    def extract_audio(video_path, output_dir):
        audio = Path(output_dir) / f"{Path(video_path).stem}_audio.wav"
        audio.write_bytes(b"audio")
        return str(audio)

    mocker.patch.object(media_tasks, "_extract_audio", side_effect=extract_audio)
    transcribe = mocker.patch.object(
        media_tasks.TranscriptionService, "transcribe_audio",
        return_value={"language": "en", "duration": 90.0, "segments": [{}]},
    )
    mocker.patch.object(
        media_tasks.TranscriptionService, "create_chunks",
        side_effect=lambda *_args, **_kwargs: [
            {"text": f"spoken words {n}", "start_time": n * 30, "end_time": n * 30 + 30} for n in range(3)
        ],
    )
    try:
        with storage.guarded_storage(tmp_path, ids.repository, ids.repository + 1_000_000) as repos:
            repos.db, repos.ids, repos.silo_id = session, ids, ids.silo
            repos.embeddings, repos.transcribe = embeddings, transcribe
            yield repos
    finally:
        session.rollback()
        collection = COLLECTION_PREFIX + str(ids.silo)
        session.execute(text("DELETE FROM langchain_pg_collection WHERE name = :name"), {"name": collection})
        session.query(Resource).filter(Resource.repository_id == ids.repository).delete()
        session.query(Media).filter(Media.silo_id == ids.silo).delete()
        session.query(Folder).filter(Folder.repository_id == ids.repository).delete()
        session.query(Repository).filter(Repository.repository_id == ids.repository).delete()
        session.query(Silo).filter(Silo.silo_id == ids.silo).delete()
        session.query(EmbeddingService).filter(EmbeddingService.service_id == ids.embedding).delete()
        session.query(AIService).filter(AIService.service_id == ids.transcription).delete()
        app = session.get(type(app), ids.app)
        if app:
            session.delete(app)
        session.delete(ids.owner)
        session.commit()
        session.close()


# ----- helpers -----


def add_folder(live, name, parent=None):
    folder = Folder(name=name, repository_id=live.own_id, parent_folder_id=parent)
    live.db.add(folder)
    live.db.commit()
    return folder.folder_id


def directory_of(live, folder_id):
    directory = live.own / FolderService.get_folder_path(folder_id, live.db) if folder_id else live.own
    live.db.commit()
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def add_document(live, name, folder=None, *, indexed=True):
    (directory_of(live, folder) / name).write_text(f"This is the searchable text of {name}")
    resource = Resource(name=name, uri=name, type=".txt", repository_id=live.own_id, folder_id=folder)
    live.db.add(resource)
    live.db.commit()
    resource_id = resource.resource_id
    if indexed:
        SiloService.index_resource(resource_id)
    return resource_id


def add_media(live, name, folder=None, *, status="ready", indexed=True, silo_only=False, **fields):
    """A media item with its file. Silo media (no repository) keeps its file in the scratch directory."""
    directory = live.scratch if silo_only else directory_of(live, folder)
    (directory / name).write_bytes(b"video")
    if indexed:
        (directory / f"{Path(name).stem}_audio.wav").write_bytes(b"audio")
    media = Media(
        name=name, silo_id=live.silo_id, repository_id=None if silo_only else live.own_id, folder_id=folder,
        source_type="upload", status=status, create_date=datetime.now(), file_path=str(directory / name),
    )
    for key, value in fields.items():
        setattr(media, key, value)
    live.db.add(media)
    live.db.commit()
    media_id = media.media_id
    if indexed:
        media = live.db.get(Media, media_id)
        SiloService.index_media_chunk(
            {"text": f"words of {name}", "start_time": 0, "end_time": 30, "chunk_index": 0}, media, live.db
        )
        live.db.commit()
    return media_id


def chunks(live):
    """Every chunk of the silo: text -> metadata."""
    statement = text(
        "SELECT e.document, e.cmetadata FROM langchain_pg_embedding e "
        "JOIN langchain_pg_collection c ON c.uuid = e.collection_id WHERE c.name = :name"
    )
    with SessionLocal() as session:
        return dict(session.execute(statement, {"name": COLLECTION_PREFIX + str(live.silo_id)}).all())


def search(live):
    """The texts a search in the silo returns."""
    with SessionLocal() as session:
        silo = session.get(Silo, live.silo_id)
        found = silo_service._get_vector_store(silo).search_similar_documents(
            COLLECTION_PREFIX + str(live.silo_id), "searchable words", silo.embedding_service, k=100
        )
    return sorted(document.page_content for document in found)


def document_text(name):
    return f"This is the searchable text of {name}"


def rows(live, model):
    key = model.resource_id if model is Resource else model.media_id if model is Media else model.folder_id
    with SessionLocal() as session:
        where = model.silo_id == live.silo_id if model is Media else model.repository_id == live.own_id
        return set(session.scalars(select(key).where(where)))


def files(live):
    return sorted(path for path in snapshot(live, live.own) if path not in ("keep.txt", "docs/inner.txt"))


def delete_document(live, resource_id):
    with SessionLocal() as session:
        return ResourceService.delete_resource(resource_id, session)


def delete_media(live, media_id):
    with SessionLocal() as session:
        return MediaService.delete_media_item(session.get(Media, media_id), session)


def delete_folder(live, folder_id):
    with SessionLocal() as session:
        FolderService.delete_folder(folder_id, session)


def failing_store(mocker, *, on_call):
    """The store's delete fails on the given call numbers (from 1) and works otherwise."""
    delete_documents = PGVectorStore.delete_documents
    calls = []

    def delete(store, *args, **kwargs):
        calls.append(None)
        if len(calls) in on_call:
            raise STORE_DOWN
        return delete_documents(store, *args, **kwargs)

    return mocker.patch.object(PGVectorStore, "delete_documents", delete)


def tree(live):
    """``docs`` with a document and a video, ``docs/audio`` with an audio and a document; content outside."""
    docs = add_folder(live, "docs")
    sub = add_folder(live, "audio", docs)
    other = add_folder(live, "other")
    item = SimpleNamespace(
        docs=docs, sub=sub, other=other,
        document=add_document(live, "a.txt", docs),
        nested=add_document(live, "b.txt", sub),
        outside=add_document(live, "c.txt", other),
        video=add_media(live, "5.mp4", docs),
        audio=add_media(live, "6.mp3", sub),
        kept_media=add_media(live, "7.mp4", other),
    )
    return item


OUTSIDE = sorted([document_text("c.txt"), "words of 7.mp4"])


# ----- folder deletion -----


def test_a_deleted_folder_leaves_nothing_to_find_and_keeps_the_rest(live):
    item = tree(live)
    assert len(search(live)) == 6

    delete_folder(live, item.docs)

    assert search(live) == OUTSIDE
    assert rows(live, Resource) == {item.outside}
    assert rows(live, Media) == {item.kept_media}
    assert rows(live, Folder) == {item.other}
    assert files(live) == ["other/7.mp4", "other/7_audio.wav", "other/c.txt"]
    assert [path.name for path in (live.own / "docs").rglob("*")] == ["inner.txt"]  # a file without a row


# One call per document before its row, one for both afterwards, then the media.
@pytest.mark.parametrize("call", [2, 4], ids=["second-document", "first-media"])
def test_a_store_failure_keeps_the_folder_and_the_repeat_finishes(live, mocker, call):
    item = tree(live)
    failure = failing_store(mocker, on_call={call})

    with pytest.raises(HTTPException) as exc:
        delete_folder(live, item.docs)

    assert (exc.value.status_code, exc.value.detail) == (500, CONTENT_NOT_DELETED_MSG)
    assert {item.docs, item.sub} <= rows(live, Folder)
    # What is still searchable still has its row and file.
    remaining = search(live)
    assert {item.video, item.audio} <= rows(live, Media)
    assert "words of 5.mp4" in remaining and (live.own / "docs" / "5.mp4").exists()
    if call == 2:
        assert len(rows(live, Resource)) == 2  # one of the two was deleted before the failure
        assert len([chunk for chunk in remaining if chunk.startswith("This is")]) == 2
    else:
        assert rows(live, Resource) == {item.outside}

    mocker.stop(failure)
    delete_folder(live, item.docs)

    assert search(live) == OUTSIDE
    assert rows(live, Folder) == {item.other}


def test_an_upload_into_the_folder_during_its_deletion_is_kept(live, mocker):
    docs = add_folder(live, "docs")
    add_document(live, "a.txt", docs)
    delete_resource = SiloService.delete_resource
    uploaded = []

    def delete_then_upload(resource_id, silo_id):
        delete_resource(resource_id, silo_id)
        if not uploaded:
            uploaded.append(None)
            with SessionLocal() as session:
                created, failed = ResourceService.create_multiple_resources(
                    [storage.upload("new.txt", b"A new searchable file")], live.own_id, session, folder_id=docs
                )
                assert not failed
                uploaded.append(created[0].resource_id)

    mocker.patch.object(SiloService, "delete_resource", side_effect=delete_then_upload)

    with pytest.raises(HTTPException) as exc:
        delete_folder(live, docs)

    assert (exc.value.status_code, exc.value.detail) == (409, CONTENT_ADDED_MSG)
    assert rows(live, Resource) == {uploaded[1]}
    assert search(live) == ["A new searchable file"]
    assert (live.own / "docs" / "new.txt").exists()

    delete_folder(live, docs)

    assert search(live) == [] and rows(live, Folder) == set()


def test_a_busy_repository_stops_the_folder_deletion_at_once(live, mocker):
    docs = add_folder(live, "docs")
    add_document(live, "a.txt", docs)
    add_document(live, "b.txt", docs)
    delete = mocker.patch.object(
        ResourceService, "delete_resource", side_effect=repository_storage.RepositoryBusyError()
    )

    with pytest.raises(HTTPException) as exc:
        delete_folder(live, docs)

    assert exc.value.status_code == 409
    delete.assert_called_once()
    assert rows(live, Folder) == {docs} and len(search(live)) == 2


# ----- single items -----


def _document_item(live):
    return add_document(live, "a.txt"), delete_document, Resource, "a.txt", document_text("a.txt")


def _media_item(live):
    return add_media(live, "5.mp4"), delete_media, Media, "5.mp4", "words of 5.mp4"


ITEMS = pytest.mark.parametrize("make_item", [_document_item, _media_item], ids=["document", "media"])


@ITEMS
def test_a_store_failure_keeps_a_single_item_and_the_repeat_removes_it(live, mocker, make_item):
    item_id, delete, model, file_name, chunk = make_item(live)
    failure = failing_store(mocker, on_call={1})

    assert delete(live, item_id) is False

    assert rows(live, model) == {item_id}
    assert (live.own / file_name).exists() and search(live) == [chunk]

    mocker.stop(failure)
    assert delete(live, item_id) is True
    assert rows(live, model) == set() and search(live) == [] and files(live) == []


@ITEMS
def test_a_retired_embedding_service_does_not_block_a_deletion(live, make_item):
    item_id, delete, model, _, _ = make_item(live)
    live.db.get(EmbeddingService, live.ids.embedding).end_of_service_at = (
        datetime.now(UTC) - timedelta(days=2)
    )
    live.db.commit()
    live.embeddings.calls = 0

    assert delete(live, item_id) is True

    assert rows(live, model) == set() and chunks(live) == {} and live.embeddings.calls == 0


@ITEMS
def test_content_is_removed_from_a_silo_that_lost_its_embedding_service(live, make_item):
    """An editor can assign a service again, which would make the deleted content searchable."""
    item_id, delete, model, _, _ = make_item(live)
    assert chunks(live) != {}
    live.db.get(Silo, live.silo_id).embedding_service_id = None
    live.db.commit()

    assert delete(live, item_id) is True

    assert rows(live, model) == set() and chunks(live) == {}


def test_an_app_deletion_stops_when_the_store_fails_and_the_repeat_finishes(live, mocker):
    document = add_document(live, "a.txt")
    live.allow_repository_delete()
    failure = mocker.patch.object(PGVectorStore, "delete_collection", side_effect=STORE_DOWN)

    with SessionLocal() as session:
        assert AppService(session).delete_app(live.ids.app) is False
    assert repository_exists(live) == (True, True) and rows(live, Resource) == {document}
    assert (live.own / "a.txt").exists()

    mocker.stop(failure)
    with SessionLocal() as session:
        assert AppService(session).delete_app(live.ids.app) is True
    assert rows(live, Resource) == set() and chunks(live) == {}
    assert not live.own.exists()


# ----- repository deletion -----


def delete_repository(live):
    with SessionLocal() as session:
        RepositoryService.delete_repository(session.get(Repository, live.own_id), session)


def repository_exists(live):
    with SessionLocal() as session:
        return session.get(Repository, live.own_id) is not None, session.get(Silo, live.silo_id) is not None


def test_a_deleted_repository_leaves_nothing_to_find(live):
    tree(live)
    live.allow_repository_delete()

    delete_repository(live)

    assert repository_exists(live) == (False, False)
    assert chunks(live) == {} and not live.own.exists()


def test_a_store_failure_keeps_the_repository_and_the_repeat_deletes_it(live, mocker):
    item = tree(live)
    live.allow_repository_delete()
    before, found = snapshot(live, folders=True), search(live)
    failure = mocker.patch.object(PGVectorStore, "delete_collection", side_effect=STORE_DOWN)

    with pytest.raises(ConnectionError):
        delete_repository(live)

    assert repository_exists(live) == (True, True)
    assert rows(live, Resource) == {item.document, item.nested, item.outside}
    assert snapshot(live, folders=True) == before and search(live) == found

    mocker.stop(failure)
    delete_repository(live)
    assert repository_exists(live) == (False, False)
    assert chunks(live) == {} and not live.own.exists()


def test_the_files_of_a_conversation_go_even_if_the_store_fails(live, mocker, no_retry_delay):
    """Its temporary repository is hidden, so nobody could repeat the deletion."""
    add_document(live, "a.txt")
    live.db.get(Repository, live.own_id).name = "_playground_1_s"
    live.db.commit()
    live.allow_repository_delete()
    mocker.patch.object(PGVectorStore, "delete_collection", side_effect=STORE_DOWN)

    with SessionLocal() as session:
        assert PlaygroundMediaService.cleanup(live.ids.app, 1, "s", session) is True

    assert repository_exists(live) == (False, False)
    assert rows(live, Resource) == set() and not live.own.exists()


def test_the_silo_of_a_conversation_is_never_visible(live, mocker, no_retry_delay):
    """It is hidden only while its repository exists, so both rows go together, before the store is asked again."""
    live.db.get(Repository, live.own_id).name = "_playground_1_s"
    live.db.get(Repository, live.own_id).type = PLAYGROUND_MEDIA_REPO_TYPE
    live.db.commit()
    live.allow_repository_delete()
    visible = []

    def fail(*_args, **_kwargs):
        with SessionLocal() as other:
            visible.append(SiloRepository.get_visible_by_id(live.silo_id, other))
        raise STORE_DOWN

    mocker.patch.object(PGVectorStore, "delete_collection", side_effect=fail)

    with SessionLocal() as session:
        assert PlaygroundMediaService.cleanup(live.ids.app, 1, "s", session) is True

    assert visible == [None, None]  # and a store that has just failed is asked only once more
    assert repository_exists(live) == (False, False)


def test_no_connection_is_held_while_the_store_works(live, mocker):
    add_document(live, "a.txt")
    live.allow_repository_delete()
    delete_collection = PGVectorStore.delete_collection
    open_transactions = []

    with SessionLocal() as session:
        def watched(*args, **kwargs):
            open_transactions.append(session.in_transaction())
            delete_collection(*args, **kwargs)

        mocker.patch.object(PGVectorStore, "delete_collection", watched)
        RepositoryService.delete_repository(session.get(Repository, live.own_id), session)

    assert open_transactions == [False, False]


def test_a_repository_that_becomes_busy_shows_that_its_content_is_gone(live, mocker):
    item = tree(live)
    lock = RepositoryRepository.lock_repository
    calls = []

    def busy_the_second_time(*args, **kwargs):
        calls.append(None)
        if len(calls) == 2:
            raise repository_storage.RepositoryBusyError()
        return lock(*args, **kwargs)

    mocker.patch.object(RepositoryRepository, "lock_repository", side_effect=busy_the_second_time)

    with pytest.raises(repository_storage.RepositoryBusyError):
        delete_repository(live)

    assert repository_exists(live) == (True, True) and chunks(live) == {}
    live.db.expire_all()
    for resource_id in (item.document, item.nested, item.outside):
        resource = live.db.get(Resource, resource_id)
        assert (resource.status, resource.error_message) == ("error", CONTENT_REMOVED_MSG)
    media = live.db.scalars(select(Media).where(Media.repository_id == live.own_id)).all()
    assert media and {(m.status, m.error_message) for m in media} == {("error", CONTENT_REMOVED_MSG)}


def test_a_repository_that_shares_its_silo_removes_only_its_own_content(live):
    """Importing a repository reuses a silo with the same name."""
    item = tree(live)
    copy = Repository(name="copy", app_id=live.ids.app, silo_id=live.silo_id, type="repo", status="active")
    live.db.add(copy)
    live.db.commit()
    copy_id, before = copy.repository_id, chunks(live)
    found = search(live)
    try:
        with SessionLocal() as session:
            RepositoryService.delete_repository(session.get(Repository, copy_id), session)

        live.db.expire_all()
        assert live.db.get(Repository, copy_id) is None and repository_exists(live) == (True, True)
        assert chunks(live) == before and search(live) == found
        assert rows(live, Resource) == {item.document, item.nested, item.outside}

        other = Repository(name="copy", app_id=live.ids.app, silo_id=live.silo_id, type="repo", status="active")
        live.db.add(other)
        live.db.commit()
        copy_id = other.repository_id
        live.allow_repository_delete()
        delete_repository(live)

        assert repository_exists(live) == (False, True) and chunks(live) == {}
    finally:
        live.db.rollback()
        live.db.query(Repository).filter(Repository.repository_id == copy_id).delete()
        live.db.commit()


def test_a_standalone_silo_reused_by_an_import_is_kept(live):
    add_document(live, "a.txt")
    live.db.get(Silo, live.silo_id).silo_type = SiloType.CUSTOM.value
    live.db.commit()
    SiloService.index_single_content(live.silo_id, "its own content", {"id": "own"}, live.db)
    live.allow_repository_delete()

    delete_repository(live)

    assert repository_exists(live) == (False, True)
    assert search(live) == ["its own content"]


def test_a_silo_can_be_deleted_while_the_store_cannot_be_reached(live, mocker):
    """Domains and SharePoint sources are already gone when they delete their silo."""
    session = live.db
    silo = SiloFactory(app=session.get(App, live.ids.app), embedding_service_id=live.ids.embedding)
    session.commit()
    silo_id = silo.silo_id
    mocker.patch.object(PGVectorStore, "collection_exists", side_effect=STORE_DOWN)
    mocker.patch.object(PGVectorStore, "delete_collection", side_effect=STORE_DOWN)

    with SessionLocal() as other:
        SiloService.delete_silo(silo_id, other)

    session.expire_all()
    assert session.get(Silo, silo_id) is None


def test_an_unreachable_qdrant_keeps_the_repository(live, mocker):
    """The real client on a closed port: "cannot be asked" is not "there is no collection"."""
    document = add_document(live, "a.txt")
    unreachable = QdrantStore(MagicMock(), url="http://127.0.0.1:1", prefer_grpc=False)
    mocker.patch.object(silo_service, "_get_vector_store", return_value=unreachable)

    with pytest.raises(Exception, match="refused"):
        delete_repository(live)

    assert repository_exists(live) == (True, True)
    assert rows(live, Resource) == {document} and (live.own / "a.txt").exists()


def test_chunks_written_during_the_repository_deletion_are_removed(live, mocker):
    document = add_document(live, "a.txt", indexed=False)
    live.allow_repository_delete()
    delete_collection = PGVectorStore.delete_collection
    calls = []

    def delete_then_index(store, *args, **kwargs):
        delete_collection(store, *args, **kwargs)
        calls.append(None)
        if len(calls) == 1:
            SiloService.index_resource(document)
            assert chunks(live) != {}

    mocker.patch.object(PGVectorStore, "delete_collection", delete_then_index)

    delete_repository(live)

    assert len(calls) == 2
    assert repository_exists(live) == (False, False) and chunks(live) == {}


# ----- documents deleted or moved while they are indexed -----


def test_a_document_deleted_before_its_chunks_are_written_leaves_none(live):
    resource_id = add_document(live, "a.txt", indexed=False)
    live.embeddings.after(1, lambda: delete_document(live, resource_id))

    SiloService.index_resource(resource_id)

    assert rows(live, Resource) == set() and search(live) == []


def test_a_document_indexed_between_the_removal_and_the_commit_leaves_no_chunks(live, mocker):
    resource_id = add_document(live, "a.txt", indexed=False)
    delete_resource = SiloService.delete_resource
    indexed = []

    def delete_then_index(*args):
        delete_resource(*args)
        if not indexed:
            indexed.append(None)
            SiloService.index_resource(resource_id)  # the row is still there
            assert search(live) == [document_text("a.txt")]

    mocker.patch.object(SiloService, "delete_resource", side_effect=delete_then_index)

    assert delete_document(live, resource_id) is True

    assert indexed and search(live) == []


@pytest.mark.parametrize("when", ["before-loading", "after-loading"])
def test_a_document_moved_while_indexed_shows_its_new_folder(live, mocker, when):
    archive = add_folder(live, "archive")
    resource_id = add_document(live, "a.txt", indexed=False)

    def move():
        with SessionLocal() as session:
            ResourceService.move_resource_to_folder(resource_id, live.own_id, archive, session)

    if when == "before-loading":
        extract = SiloService.extract_documents_from_file
        moved = []

        def move_then_extract(*args):
            if not moved:
                moved.append(None)
                move()
            return extract(*args)

        mocker.patch.object(SiloService, "extract_documents_from_file", side_effect=move_then_extract)
    else:
        live.embeddings.after(1, move)

    SiloService.index_resource(resource_id)

    [metadata] = chunks(live).values()
    assert (metadata["folder_id"], metadata["folder_path"]) == (archive, "archive")
    assert metadata["source"] == str(live.own / "archive" / "a.txt")


def test_a_folder_renamed_while_a_document_is_loaded_is_indexed_from_the_new_path(live, mocker):
    docs = add_folder(live, "docs")
    resource_id = add_document(live, "a.txt", docs, indexed=False)
    extract = SiloService.extract_documents_from_file
    paths = []

    def rename_then_extract(path, *args):
        paths.append(path)
        if len(paths) == 1:
            with SessionLocal() as session:
                FolderService.update_folder(docs, "papers", session)
        return extract(path, *args)

    mocker.patch.object(SiloService, "extract_documents_from_file", side_effect=rename_then_extract)

    SiloService.index_resource(resource_id)

    assert paths == [str(live.own / "docs" / "a.txt"), str(live.own / "papers" / "a.txt")]
    [metadata] = chunks(live).values()
    assert metadata["folder_path"] == "papers"
    live.db.expire_all()
    assert live.db.get(Resource, resource_id).status == "indexed"


def test_a_folder_renamed_while_a_document_is_embedded_shows_the_new_path(live):
    docs = add_folder(live, "docs")
    resource_id = add_document(live, "a.txt", docs, indexed=False)

    def rename():
        with SessionLocal() as session:
            FolderService.update_folder(docs, "papers", session)

    live.embeddings.after(1, rename)

    SiloService.index_resource(resource_id)

    [metadata] = chunks(live).values()
    assert metadata["folder_path"] == "papers"


def test_a_document_that_cannot_be_loaded_is_tried_only_once(live, mocker):
    resource_id = add_document(live, "a.txt", indexed=False)
    extract = mocker.patch.object(SiloService, "extract_documents_from_file", side_effect=OSError("broken"))

    with pytest.raises(silo_service.ResourceIndexingError):
        SiloService.index_resource(resource_id)

    extract.assert_called_once()
    live.db.expire_all()
    assert live.db.get(Resource, resource_id).status == "error"


# ----- media deleted while it is processed -----


def pending(live, name="5.mp4", folder=None, **fields):
    return add_media(live, name, folder, status="pending", indexed=False, **fields)


def assert_media_gone(live, media_id):
    assert media_id not in rows(live, Media)
    assert search(live) == []
    assert files(live) == []
    assert list(live.scratch.iterdir()) == []


@pytest.mark.parametrize("silo_only", [False, True], ids=["repository", "silo"])
def test_media_deleted_before_indexing_stops_the_task(live, mocker, silo_only):
    media_id = pending(live, silo_only=silo_only)
    live.transcribe.side_effect = lambda *_args, **_kwargs: (
        delete_media(live, media_id), {"language": "en", "duration": 90.0, "segments": [{}]}
    )[1]
    log_error = mocker.spy(media_tasks.logger, "error")

    media_tasks.process_media_task_sync(media_id)

    assert_media_gone(live, media_id)
    assert live.embeddings.calls == 0
    log_error.assert_not_called()


@pytest.mark.parametrize("during_chunk", [1, 2, 3], ids=["first", "second", "last"])
def test_media_deleted_between_chunks_leaves_none(live, during_chunk):
    media_id = pending(live)
    live.embeddings.after(during_chunk, lambda: delete_media(live, media_id))

    media_tasks.process_media_task_sync(media_id)

    assert_media_gone(live, media_id)
    assert live.embeddings.calls == during_chunk  # nothing more was indexed


def test_media_processed_between_the_removal_and_the_commit_leaves_no_chunks(live, mocker):
    media_id = pending(live)
    delete_chunks = SiloService.delete_media
    processed = []

    def delete_then_process(media):
        delete_chunks(media)
        if not processed:
            processed.append(None)
            media_tasks.process_media_task_sync(media_id)  # the row is still there
            assert len(search(live)) == 3

    mocker.patch.object(SiloService, "delete_media", side_effect=delete_then_process)

    assert delete_media(live, media_id) is True

    assert processed
    assert_media_gone(live, media_id)


def test_media_deleted_while_its_indexing_fails_leaves_no_chunks(live):
    media_id = pending(live)

    def delete_and_fail():
        delete_media(live, media_id)
        raise RuntimeError("the provider failed")

    live.embeddings.after(2, delete_and_fail)

    media_tasks.process_media_task_sync(media_id)

    assert_media_gone(live, media_id)


def test_media_whose_indexing_fails_is_kept_with_its_error(live):
    media_id = pending(live)

    def fail():
        raise RuntimeError("the provider failed")

    live.embeddings.after(2, fail)

    media_tasks.process_media_task_sync(media_id)

    live.db.expire_all()
    assert live.db.get(Media, media_id).status == "error"
    assert len(search(live)) == 1 and (live.own / "5.mp4").exists()


def test_media_deleted_during_its_download_leaves_no_file(live, mocker):
    media = Media(
        name="clip", silo_id=live.silo_id, repository_id=live.own_id, source_type="youtube",
        source_url="https://youtu.be/x", status="pending",
    )
    live.db.add(media)
    live.db.commit()
    media_id = media.media_id

    def download(_url, item_id, output_dir):
        delete_media(live, item_id)
        path = Path(output_dir) / f"{item_id}.mp4"
        path.write_bytes(b"video")
        return str(path)

    mocker.patch.object(media_tasks, "_download_youtube", side_effect=download)

    media_tasks.process_media_task_sync(media_id)

    assert_media_gone(live, media_id)


def test_media_in_a_folder_deleted_during_processing_leaves_nothing(live):
    docs = add_folder(live, "docs")
    media_id = pending(live, folder=docs)
    live.embeddings.after(2, lambda: delete_folder(live, docs))

    media_tasks.process_media_task_sync(media_id)

    assert_media_gone(live, media_id)
    assert rows(live, Folder) == set()


def test_media_of_a_folder_renamed_while_indexed_shows_the_new_path(live):
    docs = add_folder(live, "docs")
    media_id = pending(live, folder=docs)

    def rename():
        # Only an item that has been processing for very long does not refuse the rename.
        with SessionLocal() as session:
            session.get(Media, media_id).create_date = datetime.now() - timedelta(days=2)
            session.commit()
            FolderService.update_folder(docs, "papers", session)

    live.embeddings.after(2, rename)

    media_tasks.process_media_task_sync(media_id)

    assert {metadata["folder_path"] for metadata in chunks(live).values()} == {"papers"}


# ----- what the APIs answer -----


@pytest.fixture
def store_down(mocker):
    for name in ("delete_resource", "delete_media"):
        mocker.patch.object(SiloService, name, side_effect=STORE_DOWN)


def _urls(repos, fake_api_key, owner_headers, api):
    app_id, repository_id = repos.app.app_id, repos.repository.repository_id
    if api == "public":
        base = f"/public/v1/app/{app_id}"
        headers = {"X-API-KEY": fake_api_key.key}
        return (
            f"{base}/resources/{repository_id}/{{}}", f"{base}/repositories/{repository_id}/media/{{}}", headers,
        )
    base = f"/internal/apps/{app_id}/repositories/{repository_id}"
    return f"{base}/resources/{{}}", f"{base}/media/{{}}", owner_headers


@pytest.mark.parametrize("api", ["internal", "public"])
def test_a_failed_deletion_is_an_error_and_keeps_the_item(
    client, db_repos, owner_headers, fake_api_key, store_down, api
):
    resource_id = db_repos.add_resource("a.txt", content=b"a").resource_id
    media = Media(
        name="clip", silo_id=db_repos.repository.silo_id, repository_id=db_repos.repository.repository_id,
        source_type="upload", status="ready",
    )
    db_repos.db.add(media)
    db_repos.db.commit()
    media_id = media.media_id
    document_url, media_url, headers = _urls(db_repos, fake_api_key, owner_headers, api)
    before = snapshot(db_repos, folders=True)

    document = client.delete(document_url.format(resource_id), headers=headers)
    video = client.delete(media_url.format(media_id), headers=headers)

    assert (document.status_code, document.json()["detail"]) == (500, DELETE_FAILED_MSG)
    assert (video.status_code, video.json()["detail"]) == (500, MEDIA_DELETE_FAILED_MSG)
    assert db_repos.db.get(Resource, resource_id) is not None and db_repos.db.get(Media, media_id) is not None
    assert snapshot(db_repos, folders=True) == before


def test_a_failed_folder_deletion_is_an_error_with_its_reason(client, db_repos, owner_headers, store_down):
    folder = db_repos.add_folder("docs")
    db_repos.add_resource("a.txt", folder=folder, content=b"a")
    folder_id = folder.folder_id
    db_repos.db.commit()

    response = client.delete(
        f"/internal/apps/{db_repos.app.app_id}/repositories/{db_repos.repository.repository_id}"
        f"/folders/{folder_id}",
        headers=owner_headers,
    )

    assert (response.status_code, response.json()["detail"]) == (500, CONTENT_NOT_DELETED_MSG)
    assert db_repos.db.get(Folder, folder_id) is not None
    assert (db_repos.own / "docs" / "a.txt").exists()


def test_an_item_deleted_by_someone_else_meanwhile_is_not_an_error(db_repos, mocker):
    resource_id = db_repos.add_resource("a.txt", content=b"a").resource_id
    db_repos.db.commit()

    def delete_row(*_args):
        db_repos.db.delete(db_repos.db.get(Resource, resource_id))
        db_repos.db.commit()

    unindex = mocker.patch.object(SiloService, "delete_resource")
    unindex.side_effect = lambda *_args: delete_row() if unindex.call_count == 1 else None

    assert ResourceService.delete_resource(resource_id, db_repos.db) is True


# ----- moving things out of a folder while it is deleted -----


def attempt(move):
    """Run a move in its own session: "moved", or the status code of the refusal."""
    try:
        with SessionLocal() as session:
            move(session)
    except HTTPException as exc:
        return exc.status_code
    return "moved"


def _move_document(live, docs):
    anchor = add_document(live, "a.txt", docs)
    target = add_document(live, "b.txt", docs)

    def move(session):
        ResourceService.move_resource_to_folder(target, live.own_id, None, session)

    return anchor, ("delete_resource", target), move, Resource, target, "b.txt", document_text("b.txt")


def _move_media(live, docs):
    anchor = add_document(live, "a.txt", docs)
    target = add_media(live, "5.mp4", docs)

    def move(session):
        MediaService.move_media_to_folder(live.ids.app, target, live.own_id, None, session)

    return anchor, ("delete_media", target), move, Media, target, "5.mp4", "words of 5.mp4"


def _move_subfolder(live, docs):
    anchor = add_document(live, "a.txt", docs)
    sub = add_folder(live, "sub", docs)
    target = add_document(live, "b.txt", sub)

    def move(session):
        FolderService.move_folder(sub, None, session)

    return anchor, ("delete_resource", target), move, Resource, target, "sub/b.txt", document_text("b.txt")


def _is_about(call_args, item_id):
    item = call_args[0]
    if isinstance(item, list):
        return item_id in item
    return getattr(item, "media_id", item) == item_id


@pytest.mark.parametrize("when", ["before-it-is-reached", "between-its-vectors-and-its-row"])
@pytest.mark.parametrize("make", [_move_document, _move_media, _move_subfolder], ids=["document", "media", "subfolder"])
def test_nothing_moved_out_of_a_folder_during_its_deletion_is_lost(live, mocker, make, when):
    docs = add_folder(live, "docs")
    anchor, (method, target), move, model, target_id, path, chunk = make(live, docs)
    if when == "before-it-is-reached":
        method, target = "delete_resource", anchor
    remove = getattr(SiloService, method)
    outcome = []

    def remove_then_move(*args):
        remove(*args)
        if not outcome and _is_about(args, target):
            outcome.append(attempt(move))

    mocker.patch.object(SiloService, method, side_effect=remove_then_move)

    delete_folder(live, docs)

    [result] = outcome
    if result == "moved":
        assert target_id in rows(live, model)
        assert chunk in search(live)
        assert any(found.endswith(Path(path).name) for found in files(live))
    else:
        assert result == 409
        assert target_id not in rows(live, model) and search(live) == [] and files(live) == []


def test_moving_out_works_again_after_a_failed_folder_deletion(live, mocker):
    docs = add_folder(live, "docs")
    resource_id = add_document(live, "a.txt", docs)
    failure = failing_store(mocker, on_call={1})
    with pytest.raises(HTTPException):
        delete_folder(live, docs)
    mocker.stop(failure)

    assert attempt(lambda s: ResourceService.move_resource_to_folder(resource_id, live.own_id, None, s)) == "moved"


def test_a_failed_second_deletion_does_not_let_things_out_of_the_first(live, mocker):
    docs = add_folder(live, "docs")
    add_document(live, "a.txt", docs)
    other = add_document(live, "b.txt", docs)
    remove = SiloService.delete_resource
    state = {"nested": False, "failing": False}
    outcome = []

    def remove_with_a_second_deletion(*args):
        if state["failing"]:
            raise STORE_DOWN
        if not state["nested"]:
            state.update(nested=True, failing=True)
            with pytest.raises(HTTPException):
                delete_folder(live, docs)
            state["failing"] = False
            outcome.append(attempt(lambda s: ResourceService.move_resource_to_folder(other, live.own_id, None, s)))
        remove(*args)

    mocker.patch.object(SiloService, "delete_resource", side_effect=remove_with_a_second_deletion)

    delete_folder(live, docs)

    assert outcome == [409]


def after_the_first_removal(mocker, happens, seconds=0):
    """Run ``happens`` when the first document's search content is removed, which takes ``seconds``."""
    remove = SiloService.delete_resource
    late = [0]
    mocker.patch.object(folder_service, "monotonic", side_effect=lambda: time.monotonic() + late[0])

    def then(*args):
        remove(*args)
        if not late[0]:
            late[0] = seconds or 1
            happens()

    mocker.patch.object(SiloService, "delete_resource", side_effect=then)


def set_mark(folder_id, value):
    with SessionLocal() as session:
        session.get(Folder, folder_id).status = value
        session.commit()


def test_a_long_folder_deletion_renews_its_mark(live, mocker):
    docs = add_folder(live, "docs")
    add_document(live, "a.txt", docs)
    add_document(live, "b.txt", docs)
    after_the_first_removal(mocker, lambda: set_mark(docs, f"deleting:1:{int(time.time()) - 500}"), seconds=500)
    marks = []
    delete = ResourceService.delete_resource

    def record(*args, **kwargs):
        with SessionLocal() as session:
            marks.append(session.get(Folder, docs).status)
        return delete(*args, **kwargs)

    mocker.patch.object(ResourceService, "delete_resource", side_effect=record)

    delete_folder(live, docs)

    assert len(marks) == 2 and int(marks[1].split(":")[2]) > time.time() - 100


def test_a_folder_deletion_may_take_longer_than_a_mark_lasts(live, mocker):
    docs = add_folder(live, "docs")
    for n in range(4):
        add_document(live, f"{n}.txt", docs)
    late = [0]
    mocker.patch.object(folder_service, "monotonic", side_effect=lambda: time.monotonic() + late[0])
    remove = SiloService.delete_resource

    def slow(*args):
        remove(*args)
        late[0] += 300

    mocker.patch.object(SiloService, "delete_resource", side_effect=slow)

    delete_folder(live, docs)

    assert rows(live, Folder) == rows(live, Resource) == set()


def test_a_mark_that_expired_only_for_the_others_stops_the_deletion(live, mocker):
    """The clock jumped, or the machine was suspended: the deletion itself did not see the time pass."""
    docs = add_folder(live, "docs")
    add_document(live, "a.txt", docs)
    second = add_document(live, "b.txt", docs)

    def meanwhile():
        set_mark(docs, "deleting:1:1000")
        assert attempt(lambda s: ResourceService.move_resource_to_folder(second, live.own_id, None, s)) == "moved"

    after_the_first_removal(mocker, meanwhile)

    with pytest.raises(HTTPException) as exc:
        delete_folder(live, docs)

    assert exc.value.status_code == 409
    live.db.expire_all()
    assert live.db.get(Resource, second) and search(live) == [document_text("b.txt")]
    assert live.db.get(Folder, docs).status == "active"


@pytest.mark.parametrize("other", ["none", "running", "finished"])
def test_a_folder_deletion_whose_mark_expired_stops(live, mocker, other):
    """The first document took longer than a mark lasts, and the second one was moved out. Meanwhile another
    deletion of the folder may have marked it again, or finished."""
    docs = add_folder(live, "docs")
    add_document(live, "a.txt", docs)
    second = add_document(live, "b.txt", docs)
    marks = {"none": "deleting:1:1000", "running": f"deleting:1:{int(time.time())}"}

    def meanwhile():
        set_mark(docs, "deleting:1:1000")
        assert attempt(lambda s: ResourceService.move_resource_to_folder(second, live.own_id, None, s)) == "moved"
        if other == "finished":
            with SessionLocal() as session:
                session.execute(text('DELETE FROM "Resource" WHERE folder_id = :id'), {"id": docs})
                session.delete(session.get(Folder, docs))
                session.commit()
        else:
            set_mark(docs, marks[other])

    after_the_first_removal(mocker, meanwhile, seconds=1000)

    with pytest.raises(HTTPException) as exc:
        delete_folder(live, docs)

    assert exc.value.status_code == 409
    live.db.expire_all()
    assert live.db.get(Resource, second) and search(live) == [document_text("b.txt")]
    if other != "finished":  # the mark is not its own any more
        assert live.db.get(Folder, docs).status == marks[other]


@pytest.mark.parametrize("make", [_move_document, _move_media, _move_subfolder], ids=["document", "media", "subfolder"])
def test_the_slow_item_itself_is_kept_if_it_was_moved_out(live, mocker, make):
    """Its search content is gone already, but the row and the file in the new place stay."""
    docs = add_folder(live, "docs")
    _, (method, target), move, model, target_id, path, _ = make(live, docs)
    remove = getattr(SiloService, method)
    late, outcome = [0], []
    mocker.patch.object(folder_service, "monotonic", side_effect=lambda: time.monotonic() + late[0])

    def slow(*args):
        remove(*args)
        if not outcome and _is_about(args, target):
            late[0] = 1000
            set_mark(docs, "deleting:1:1000")
            outcome.append(attempt(move))

    mocker.patch.object(SiloService, method, side_effect=slow)

    with pytest.raises(HTTPException) as exc:
        delete_folder(live, docs)

    assert outcome == ["moved"] and exc.value.status_code == 409
    assert target_id in rows(live, model)
    assert any(found.endswith(Path(path).name) for found in files(live))


def test_a_deletion_that_could_not_mark_the_folder_leaves_the_mark_of_another(live, mocker):
    docs = add_folder(live, "docs")
    add_document(live, "a.txt", docs)
    mark = f"deleting:1:{int(time.time())}"
    set_mark(docs, mark)
    mocker.patch.object(folder_service._DeletionMark, "place", side_effect=RuntimeError("no connection"))

    with pytest.raises(HTTPException) as exc:
        delete_folder(live, docs)

    assert exc.value.status_code == 500
    live.db.expire_all()
    assert live.db.get(Folder, docs).status == mark


def test_a_mark_left_by_a_killed_deletion_expires(live):
    docs = add_folder(live, "docs")
    resource_id = add_document(live, "a.txt", docs)
    live.db.get(Folder, docs).status = "deleting:1:1000"
    live.db.commit()

    assert attempt(lambda s: ResourceService.move_resource_to_folder(resource_id, live.own_id, None, s)) == "moved"


def test_the_move_routes_answer_409_while_the_folder_is_deleted(client, db_repos, owner_headers):
    folder = db_repos.add_folder("docs")
    sub = db_repos.add_folder("sub", parent=folder)
    resource_id = db_repos.add_resource("a.txt", folder=folder, content=b"a").resource_id
    media = Media(
        name="clip", silo_id=db_repos.repository.silo_id, repository_id=db_repos.repository.repository_id,
        folder_id=sub.folder_id, source_type="upload", status="ready",
    )
    db_repos.db.add(media)
    folder.status = f"deleting:1:{int(time.time())}"
    db_repos.db.commit()
    media_id, sub_id = media.media_id, sub.folder_id
    base = f"/internal/apps/{db_repos.app.app_id}/repositories/{db_repos.repository.repository_id}"
    before = snapshot(db_repos, folders=True)

    responses = [
        client.post(f"{base}/resources/{resource_id}/move", data={}, headers=owner_headers),
        client.post(f"{base}/media/{media_id}/move", data={}, headers=owner_headers),
        client.post(f"{base}/folders/{sub_id}/move", json={"new_parent_folder_id": None}, headers=owner_headers),
    ]

    assert [response.status_code for response in responses] == [409, 409, 409], [r.text for r in responses]
    assert all("being deleted" in response.json()["detail"] for response in responses)
    assert snapshot(db_repos, folders=True) == before


# ----- a lost database connection -----


def recorded_sessions(mocker, module):
    """The sessions ``module`` opens, in order."""
    opened = []
    factory = module.SessionLocal

    def open_one():
        opened.append(factory())
        return opened[-1]

    mocker.patch.object(module, "SessionLocal", side_effect=open_one)
    return opened


def terminate(pid):
    """End the server process ``pid``, asking from a connection that is not the one it serves."""
    with SessionLocal() as session, SessionLocal() as other:
        if session.scalar(text("SELECT pg_backend_pid()")) == pid:
            # The pool handed out that very connection: take another while holding it, then give it back idle.
            other.connection()
            session.commit()
            session = other
        session.execute(text("SELECT pg_terminate_backend(:pid, 5000)"), {"pid": pid})


@pytest.mark.parametrize("deleted", [False, True], ids=["item-kept", "item-deleted"])
def test_the_media_task_recovers_from_a_lost_connection(live, mocker, deleted):
    media_id = pending(live)
    sessions = recorded_sessions(mocker, media_tasks)

    def lose_the_connection():
        pid = sessions[0].scalar(text("SELECT pg_backend_pid()"))
        if deleted:
            delete_media(live, media_id)
        terminate(pid)

    live.embeddings.after(2, lose_the_connection)

    media_tasks.process_media_task_sync(media_id)

    if deleted:
        assert_media_gone(live, media_id)
    else:
        live.db.expire_all()
        assert live.db.get(Media, media_id).status == "error"


@pytest.mark.parametrize("deleted", [False, True], ids=["item-kept", "item-deleted"])
def test_document_indexing_holds_no_connection_that_can_be_lost(live, mocker, deleted):
    resource_id = add_document(live, "a.txt", indexed=False)
    sessions = recorded_sessions(mocker, silo_service)
    ensure_active = silo_service._ensure_embedding_active
    pids = []

    def note_the_connection(service):
        pids.append(sessions[0].scalar(text("SELECT pg_backend_pid()")))
        ensure_active(service)

    mocker.patch.object(silo_service, "_ensure_embedding_active", side_effect=note_the_connection)

    def lose_the_connection():
        if deleted:
            delete_document(live, resource_id)
        terminate(pids[0])

    live.embeddings.after(1, lose_the_connection)

    SiloService.index_resource(resource_id)

    if deleted:
        assert rows(live, Resource) == set() and search(live) == []
    else:
        live.db.expire_all()
        assert live.db.get(Resource, resource_id).status == "indexed"
        assert search(live) == [document_text("a.txt")]


# ----- the removal after the row is gone -----


@pytest.fixture
def no_retry_delay(mocker):
    mocker.patch.object(silo_service, "REMOVAL_RETRY_DELAYS", (0, 0))


def test_the_second_document_removal_is_tried_again(live, mocker, no_retry_delay):
    resource_id = add_document(live, "a.txt", indexed=False)
    remove = SiloService.delete_resource
    calls = []

    def fail_the_second_twice(*args):
        calls.append(None)
        if len(calls) in (2, 3):
            raise STORE_DOWN
        remove(*args)
        if len(calls) == 1:
            SiloService.index_resource(resource_id)  # a chunk written before the row is gone

    mocker.patch.object(SiloService, "delete_resource", side_effect=fail_the_second_twice)

    assert delete_document(live, resource_id) is True

    assert len(calls) == 4 and search(live) == []


def test_the_second_media_removal_is_tried_again(live, mocker, no_retry_delay):
    media_id = pending(live)
    remove = SiloService.delete_media
    calls = []

    def fail_the_second_twice(media):
        calls.append(None)
        if len(calls) in (2, 3):
            raise STORE_DOWN
        remove(media)
        if len(calls) == 1:
            media_tasks.process_media_task_sync(media_id)  # all chunks written before the row is gone

    mocker.patch.object(SiloService, "delete_media", side_effect=fail_the_second_twice)

    assert delete_media(live, media_id) is True

    assert len(calls) == 4
    assert_media_gone(live, media_id)


def test_the_indexer_tries_again_to_discard_a_deleted_document(live, mocker, no_retry_delay):
    resource_id = add_document(live, "a.txt", indexed=False)

    def delete_then_break_the_store_once():
        delete_document(live, resource_id)
        failing_store(mocker, on_call={1})

    live.embeddings.after(1, delete_then_break_the_store_once)

    SiloService.index_resource(resource_id)

    assert search(live) == []


def test_the_media_task_tries_again_to_discard_a_deleted_item(live, mocker, no_retry_delay):
    media_id = pending(live)

    def delete_then_break_the_store_once():
        delete_media(live, media_id)
        failing_store(mocker, on_call={1})

    live.embeddings.after(2, delete_then_break_the_store_once)

    media_tasks.process_media_task_sync(media_id)

    assert_media_gone(live, media_id)


# ----- one removal for a folder's documents -----


def test_a_folder_removes_its_documents_once_more_in_one_call(live, mocker):
    docs = add_folder(live, "docs")
    ids = [add_document(live, name, docs) for name in ("a.txt", "b.txt", "c.txt")]
    delete_documents = PGVectorStore.delete_documents
    filters = []

    def record(store, *args, **kwargs):
        filters.append(kwargs["ids"]["resource_id"])
        return delete_documents(store, *args, **kwargs)

    mocker.patch.object(PGVectorStore, "delete_documents", record)

    delete_folder(live, docs)

    assert filters == [{"$eq": i} for i in ids] + [{"$in": ids}]


def test_a_folder_deletion_that_stops_early_still_removes_what_it_deleted(live, mocker):
    docs = add_folder(live, "docs")
    first = add_document(live, "a.txt", docs, indexed=False)
    second = add_document(live, "b.txt", docs)
    remove = SiloService.delete_resource

    def fail_on_the_second(*args):
        if args[0] == second:
            raise STORE_DOWN
        remove(*args)
        if args[0] == first and first in rows(live, Resource):
            SiloService.index_resource(first)  # a chunk written before the row is gone

    mocker.patch.object(SiloService, "delete_resource", side_effect=fail_on_the_second)

    with pytest.raises(HTTPException):
        delete_folder(live, docs)

    assert rows(live, Resource) == {second} and search(live) == [document_text("b.txt")]


# ----- smaller fixes -----


def test_a_task_of_a_deleted_item_reports_no_success(live, mocker):
    media_id = pending(live)
    live.embeddings.after(1, lambda: delete_media(live, media_id))
    success = mocker.spy(media_tasks.ServiceHealthService, "record_success")
    info = mocker.spy(media_tasks.logger, "info")

    media_tasks.process_media_task_sync(media_id)

    assert media_tasks.EmbeddingService not in [call.args[0] for call in success.call_args_list]
    assert not [call for call in info.call_args_list if str(call.args[0]).startswith("Indexed ")]


def test_a_failed_extraction_of_a_deleted_item_removes_only_its_own_files(live, mocker):
    media_id = pending(live)
    others = []

    def delete_then_fail(video_path, output_dir):
        delete_media(live, media_id)
        other = Path(output_dir) / f"{Path(video_path).stem}_audio.wav"
        other.write_bytes(b"of somebody else")  # the extraction itself writes in a private directory
        others.append(other)
        raise ValueError("the audio could not be read")

    mocker.patch.object(media_tasks, "_extract_audio", side_effect=delete_then_fail)

    media_tasks.process_media_task_sync(media_id)

    assert others[0].read_bytes() == b"of somebody else"
    others[0].unlink()
    assert_media_gone(live, media_id)


def test_youtube_media_is_not_added_to_a_folder_deleted_meanwhile(live, mocker):
    docs = add_folder(live, "docs")
    silo_of = MediaService._repository_silo_id

    def delete_the_folder_first(repository_id, db):
        delete_folder(live, docs)
        return silo_of(repository_id, db)

    mocker.patch.object(MediaService, "_repository_silo_id", side_effect=delete_the_folder_first)

    with SessionLocal() as session, pytest.raises(HTTPException) as exc:
        asyncio.run(MediaService.create_media_from_youtube(
            "https://youtu.be/x", live.own_id, docs, session, MagicMock()
        ))

    assert exc.value.status_code == 404
    assert rows(live, Media) == set()


def test_youtube_media_is_inserted_under_the_lock_and_off_the_event_loop(live, mocker):
    lock = repository_storage.RepositoryRepository.lock_repository
    on_loop = []

    def record(*args, **kwargs):
        try:
            asyncio.get_running_loop()
            on_loop.append(True)
        except RuntimeError:
            on_loop.append(False)
        lock(*args, **kwargs)

    mocker.patch.object(repository_storage.RepositoryRepository, "lock_repository", side_effect=record)

    with SessionLocal() as session:
        media = asyncio.run(MediaService.create_media_from_youtube(
            "https://youtu.be/x", live.own_id, None, session, MagicMock()
        ))
        media_id = media.media_id

    assert on_loop == [False]
    assert rows(live, Media) == {media_id}


def test_deleting_where_pgvector_never_created_its_tables_is_not_an_error(test_engine):
    """The real driver's error: an empty schema as the whole search path."""
    schema = f"empty_{uuid.uuid4().hex}"
    with test_engine.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    empty = create_engine(test_engine.url, connect_args={"options": f"-csearch_path={schema}"})
    try:
        store = PGVectorStore(SimpleNamespace(engine=empty))
        store.delete_documents("silo_1", ids={"resource_id": {"$eq": 1}})
        store.delete_collection("silo_1")
    finally:
        empty.dispose()
        with test_engine.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}"'))


# ----- one reindex per document at a time -----


def reindex(resource_id):
    SiloService.reindex_resource(SimpleNamespace(resource_id=resource_id))


def test_two_reindexes_at_once_keep_the_document_searchable(live, mocker):
    """Both used to write their chunks and then delete those of the other."""
    resource_id = add_document(live, "a.txt")
    both_written = threading.Barrier(2, timeout=10)
    index_documents = PGVectorStore.index_documents

    def index_then_wait(*args, **kwargs):
        index_documents(*args, **kwargs)
        with contextlib.suppress(threading.BrokenBarrierError):
            both_written.wait()

    mocker.patch.object(PGVectorStore, "index_documents", index_then_wait)

    def run():
        try:
            reindex(resource_id)
            return "done"
        except ConflictError:
            both_written.abort()  # the other run is alone
            return "refused"

    with ThreadPoolExecutor(2) as pool:
        outcomes = sorted(run.result() for run in [pool.submit(run) for _ in range(2)])

    assert search(live) == [document_text("a.txt")]
    assert outcomes == ["done", "refused"]


def test_a_document_can_be_reindexed_again_after_a_success_or_a_failure(live, mocker):
    resource_id = add_document(live, "a.txt")
    reindex(resource_id)
    index_documents = mocker.patch.object(PGVectorStore, "index_documents", side_effect=STORE_DOWN)
    with pytest.raises(silo_service.ResourceIndexingError):
        reindex(resource_id)
    mocker.stop(index_documents)

    reindex(resource_id)

    assert search(live) == [document_text("a.txt")]


def test_a_reindex_that_lost_its_turn_deletes_nothing(live):
    """Without the lock another run may be writing: duplicates are better than no chunks."""
    resource_id = add_document(live, "a.txt")

    def drop_the_lock():
        with SessionLocal() as session:
            session.execute(text(
                "SELECT pg_terminate_backend(pid) FROM pg_locks WHERE locktype = 'advisory' AND objid = :id "
                "AND database = (SELECT oid FROM pg_database WHERE datname = current_database())"
            ), {"id": resource_id})

    live.embeddings.after(1, drop_the_lock)

    with pytest.raises(DBAPIError):
        reindex(resource_id)

    assert search(live) == [document_text("a.txt")] * 2


def test_the_clean_up_keeps_a_folder_of_the_user_named_like_a_staging_directory(live):
    theirs = directory_of(live, add_folder(live, f".download-{'ab' * 16}"))
    left_over = live.own / f".download-{'cd' * 16}"
    left_over.mkdir()
    two_days_ago = time.time() - 2 * 86400
    for directory in (theirs, left_over):
        (directory / "2024.pdf").write_bytes(b"x")
        os.utime(directory / "2024.pdf", (two_days_ago, two_days_ago))
        os.utime(directory, (two_days_ago, two_days_ago))

    assert file_cleanup_worker._remove_stale_media_directories(str(live.base)) == 1

    assert (theirs / "2024.pdf").is_file() and not left_over.exists()
