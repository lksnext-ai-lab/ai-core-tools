"""Many uploads or deletes at once against a small connection pool, and files deleted during their indexing.

The real routes, the real database and the real PGVector store; only the embedding model is fake (and slow).
Every session, the vector store's included, is bound to an engine whose pool is much smaller than the load.
"""

import asyncio
import threading
import time
from collections import Counter

import httpx
import pytest
from db.database import SessionLocal
from db.database import db as database
from db.database import engine as application_engine
from langchain_core.embeddings import Embeddings
from models.api_key import APIKey
from models.media import Media
from models.repository import Repository
from models.resource import Resource
from models.silo import Silo
from services.resource_service import ResourceService
from sqlalchemy import create_engine, select, text
from tools.vector_store_factory import VectorStoreFactory
from tools.vector_stores.pgvector_store import PGVectorStore

from tests import _repository_storage as storage
from tests.factories import (
    AppFactory,
    EmbeddingServiceFactory,
    SiloFactory,
    build_api_key,
    configure_factories,
)

API_KEY = "upload-load-test-key-for-integration-only"  # pragma: allowlist secret
INDEXING_SECONDS = 0.3


class SlowEmbeddings(Embeddings):
    """A provider that takes a while, and can run a callback in the middle of a call."""

    on_documents = None
    seconds = INDEXING_SECONDS

    def __init__(self):
        self.running, self.most_at_once = 0, 0
        self._lock = threading.Lock()

    def embed_documents(self, texts):
        with self._lock:
            self.running += 1
            self.most_at_once = max(self.most_at_once, self.running)
        if self.on_documents:
            callback, self.on_documents = self.on_documents, None
            callback()
        time.sleep(self.seconds)
        with self._lock:
            self.running -= 1
        return [[1.0, 0.0, 0.0] for _ in texts]

    def embed_query(self, _text):
        return [1.0, 0.0, 0.0]


@pytest.fixture
def server(test_engine, tmp_path, monkeypatch, mocker):
    """A committed repository that indexes for real, and a connection pool of 8."""
    session = SessionLocal()
    configure_factories(session)
    app = AppFactory()
    embedding = EmbeddingServiceFactory(app=app)
    silo = SiloFactory(app=app, embedding_service_id=embedding.service_id)
    repository = Repository(name="repo", app_id=app.app_id, silo_id=silo.silo_id, type="repo", status="active")
    api_key = build_api_key(API_KEY, name="load", app_id=app.app_id, user_id=app.owner.user_id, is_active=True)
    session.add_all([repository, api_key])
    session.commit()
    app_id, repository_id, silo_id, owner = app.app_id, repository.repository_id, silo.silo_id, app.owner

    embeddings = SlowEmbeddings()
    mocker.patch("tools.vector_stores.pgvector_store.get_embeddings_model", return_value=embeddings)
    small = create_engine(test_engine.url, pool_size=5, max_overflow=3, pool_timeout=3)
    monkeypatch.setattr(database, "engine", small)
    monkeypatch.setattr(VectorStoreFactory, "_instances", {})
    SessionLocal.configure(bind=small)
    try:
        with storage.guarded_storage(tmp_path, repository_id, repository_id + 1_000_000) as repos:
            repos.url = f"/public/v1/app/{app_id}/resources/{repository_id}"
            repos.media_url = f"/public/v1/app/{app_id}/repositories/{repository_id}/media/{{}}"
            repos.embeddings = embeddings
            repos.silo_id = silo_id
            yield repos
    finally:
        SessionLocal.configure(bind=application_engine)
        small.dispose()
        session.rollback()
        session.execute(
            text("DELETE FROM langchain_pg_collection WHERE name = :name"), {"name": f"silo_{silo_id}"}
        )
        session.query(Resource).filter(Resource.repository_id == repository_id).delete()
        session.query(Media).filter(Media.repository_id == repository_id).delete()
        session.query(APIKey).filter(APIKey.app_id == app_id).delete()
        session.query(Repository).filter(Repository.repository_id == repository_id).delete()
        session.query(Silo).filter(Silo.silo_id == silo_id).delete()
        session.delete(embedding)
        session.flush()
        session.delete(app)
        session.delete(owner)
        session.commit()
        session.close()


def post_at_once(url, names_per_request):
    """One upload request per list of names, all sent together to one server process."""
    from main import app

    async def send():
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test", timeout=60) as client:
            return await asyncio.gather(*[
                client.post(
                    url,
                    files=[
                        ("files", (name, f"This is the searchable text of {name}".encode(), "text/plain"))
                        for name in names
                    ],
                    headers={"X-API-KEY": API_KEY},
                )
                for names in names_per_request
            ])

    return asyncio.run(send())


def stored(repository_id):
    with SessionLocal() as session:
        statement = select(Resource.uri, Resource.status).where(Resource.repository_id == repository_id)
        return dict(session.execute(statement).all())


def files_on_disk(repos):
    return sorted(path.name for path in repos.own.iterdir() if path.is_file() and path.name != "keep.txt")


def delete_at_once(urls):
    from main import app

    async def send():
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test", timeout=60) as client:
            return await asyncio.gather(*[client.delete(url, headers={"X-API-KEY": API_KEY}) for url in urls])

    return asyncio.run(send())


def vectors_of(repos):
    with SessionLocal() as session:
        return session.scalar(
            text(
                "SELECT count(*) FROM langchain_pg_embedding e JOIN langchain_pg_collection c "
                "ON e.collection_id = c.uuid WHERE c.name = :name"
            ),
            {"name": f"silo_{repos.silo_id}"},
        )


def use_slots(monkeypatch, slots, wait_seconds, *, per_app=None, max_waiting=None, kind="UPLOADS"):
    from routers.controls import upload_bulkhead

    bulkhead = upload_bulkhead.Bulkhead(kind, slots, per_app=per_app, max_waiting=max_waiting)
    monkeypatch.setattr(upload_bulkhead, kind, bulkhead)
    monkeypatch.setattr(upload_bulkhead, "WAIT_SECONDS", wait_seconds)


def test_the_request_holds_no_connection_while_indexing(server):
    held = []
    server.embeddings.on_documents = lambda: held.append(database.engine.pool.checkedout())

    [response] = post_at_once(server.url, [["a.txt"]])

    assert response.status_code == 201, response.text
    assert held == [0]  # not even the indexing session holds one


def test_twenty_uploads_at_once_are_all_indexed(server, monkeypatch):
    use_slots(monkeypatch, 2, 60)
    names = [f"doc{n}.txt" for n in range(20)]

    responses = post_at_once(server.url, [[name] for name in names])

    assert Counter(response.status_code for response in responses) == {201: 20}
    assert [response.json()["indexing_failures"] for response in responses] == [[]] * 20
    assert stored(server.own_id) == dict.fromkeys(names, "indexed")


def test_uploads_without_a_free_slot_are_refused_and_leave_nothing(server, monkeypatch):
    use_slots(monkeypatch, 1, 0.5)
    names = [f"doc{n}.txt" for n in range(20)]

    responses = post_at_once(server.url, [[name] for name in names])

    codes = Counter(response.status_code for response in responses)
    assert set(codes) == {201, 503}, codes
    assert all(response.headers["Retry-After"] for response in responses if response.status_code == 503)
    accepted = [name for name, response in zip(names, responses) if response.status_code == 201]
    assert stored(server.own_id) == dict.fromkeys(accepted, "indexed")
    assert files_on_disk(server) == sorted(accepted)


def test_files_deleted_while_their_batch_is_indexed(server):
    def delete_the_first_two():
        with SessionLocal() as session:
            statement = select(Resource).where(Resource.repository_id == server.own_id)
            ids = [r.resource_id for r in session.scalars(statement) if r.uri in ("a.txt", "b.txt")]
            for resource_id in ids:
                assert ResourceService.delete_resource(resource_id, session) is True

    server.embeddings.on_documents = delete_the_first_two

    [response] = post_at_once(server.url, [["a.txt", "b.txt", "c.txt"]])

    assert response.status_code == 201, response.text
    body = response.json()
    assert [r["uri"] for r in body["created_resources"]] == ["c.txt"]
    assert sorted(f["filename"] for f in body["failed_files"]) == ["a.txt", "b.txt"]
    assert body["indexing_failures"] == []
    assert stored(server.own_id) == {"c.txt": "indexed"}


def test_one_app_takes_only_its_share_of_the_slots(server, monkeypatch):
    use_slots(monkeypatch, 4, 60, per_app=2)

    responses = post_at_once(server.url, [[f"doc{n}.txt"] for n in range(8)])

    assert Counter(response.status_code for response in responses) == {201: 8}
    assert server.embeddings.most_at_once == 2


def test_uploads_beyond_the_waiting_limit_are_refused_at_once(server, monkeypatch):
    use_slots(monkeypatch, 1, 60, max_waiting=2)
    server.embeddings.seconds = 1.5

    responses = post_at_once(server.url, [[f"doc{n}.txt"] for n in range(10)])

    assert Counter(response.status_code for response in responses) == {201: 3, 503: 7}
    refused = [response for response in responses if response.status_code == 503]
    assert all(response.headers["Retry-After"] for response in refused)
    # They did not wait for a slot: the one that runs takes longer than any of them.
    assert max(response.elapsed.total_seconds() for response in refused) < 1.5


def test_forty_deletes_at_once_remove_every_vector(server, monkeypatch):
    server.embeddings.seconds = 0
    names = [f"doc{n}.txt" for n in range(40)]
    [uploaded] = post_at_once(server.url, [names])
    assert uploaded.status_code == 201, uploaded.text
    ids = [resource["resource_id"] for resource in uploaded.json()["created_resources"]]
    assert vectors_of(server) == 40
    use_slots(monkeypatch, 2, 60, kind="DELETIONS")

    responses = delete_at_once([f"{server.url}/{resource_id}" for resource_id in ids])

    assert Counter(response.status_code for response in responses) == {200: 40}
    assert stored(server.own_id) == {}
    assert files_on_disk(server) == []
    assert vectors_of(server) == 0


def _document(server):
    [uploaded] = post_at_once(server.url, [["a.txt"]])
    return f"{server.url}/{uploaded.json()['created_resources'][0]['resource_id']}"


def _media_item(server):
    (server.own / "5.mp4").write_bytes(b"video")
    with SessionLocal() as session:
        media = Media(
            name="clip", silo_id=server.silo_id, repository_id=server.own_id, source_type="upload",
            status="ready", file_path=str(server.own / "5.mp4"),
        )
        session.add(media)
        session.commit()
        return server.media_url.format(media.media_id)


@pytest.mark.parametrize("make_item", [_document, _media_item], ids=["document", "media"])
def test_a_delete_holds_no_request_connection_during_the_vector_call(server, mocker, make_item):
    url = make_item(server)
    held = []
    delete_documents = PGVectorStore.delete_documents

    def record(store, *args, **kwargs):
        held.append(database.engine.pool.checkedout())
        return delete_documents(store, *args, **kwargs)

    mocker.patch.object(PGVectorStore, "delete_documents", record)

    [response] = delete_at_once([url])

    assert response.status_code == 200, response.text
    assert set(held) == {1}  # the one of the silo's own session, in every call
