"""Files stored without indexing (FR-21) and repository downloads (FR-22).

Nothing creates ``not_indexed`` files through the APIs yet, so the tests insert the row and write its file.
Every test runs on the guarded storage of ``tests/_repository_storage.py``: ``live`` uses committed rows (for
the code that opens its own sessions), ``db_repos`` the test's session (for the HTTP routes).
"""

import io
import logging
from urllib.parse import quote

import pytest
from db.database import SessionLocal
from fastapi import HTTPException
from models.repository import Repository
from models.resource import INDEXING_UNFINISHED_MSG, RESOURCE_STATUS_NOT_INDEXED, Resource
from models.silo import Silo, SiloType
from repositories.repository_repository import RepositoryRepository
from services import folder_service, resource_service, silo_service
from services.folder_service import CONTENT_NOT_DELETED_MSG, FolderService
from services.repository_service import RepositoryService
from services.resource_service import ResourceService
from services.silo_service import NOT_INDEXED_REINDEX_MSG, SiloService
from tools.repository_file_tools import create_repository_file_tool
from tools.vector_stores.pgvector_store import PGVectorStore
from utils.error_handlers import ConflictError

from tests import _repository_storage as storage
from tests.integration import test_repository_deleted_content as content
from tests.integration.routers.internal._eos_helpers import headers_for
from tests.integration.test_repository_deleted_content import (
    STORE_DOWN,
    add_document,
    add_folder,
    delete_document,
    delete_folder,
    directory_of,
    document_text,
    failing_store,
    files,
    rows,
    search,
)

db_repos = storage.db_repos  # the guarded fixtures
live = content.live  # committed rows

NAME = "informe año ñ.xlsx"


def add_unindexed(live, name, folder=None, content=b"not indexed content"):
    (directory_of(live, folder) / name).write_bytes(content)
    resource = Resource(
        name=name.rsplit(".", 1)[0], uri=name, type="." + name.rsplit(".", 1)[1],
        status=RESOURCE_STATUS_NOT_INDEXED, repository_id=live.own_id, folder_id=folder,
    )
    live.db.add(resource)
    live.db.commit()
    return resource.resource_id


def state(live, resource_id):
    live.db.commit()
    resource = live.db.get(Resource, resource_id)
    live.db.refresh(resource)
    return resource.status, resource.error_message, resource.uri, resource.folder_id


def has_collection(live):
    return SiloService._has_collection(live.silo_id, live.db)  # raises if the store cannot be asked


@pytest.fixture
def logs(caplog):
    """``caplog`` on the services' loggers, which do not propagate to the root one."""
    loggers = [logging.getLogger(module.__name__) for module in (folder_service, resource_service, silo_service)]
    for logger in loggers:
        logger.addHandler(caplog.handler)
    yield caplog
    for logger in loggers:
        logger.removeHandler(caplog.handler)


@pytest.fixture
def no_vector_store(mocker):
    """The vector store is down, and any attempt to reach it is recorded."""
    return mocker.patch.object(silo_service, "_get_vector_store", side_effect=STORE_DOWN)


def assert_untouched(live, spy):
    assert spy.call_count == 0
    assert live.embeddings.calls == 0


# ----- a repository with only unindexed files and no collection -----


def test_a_normal_file_without_a_collection_is_moved_and_renamed_quietly(live, mocker, logs):
    update = mocker.spy(PGVectorStore, "update_documents_metadata")
    folder = add_folder(live, "reports")
    target = add_folder(live, "archive")
    resource_id = add_document(live, "a.txt", folder, indexed=False)

    ResourceService.move_resource_to_folder(resource_id, live.own_id, target, live.db)
    FolderService.update_folder(target, "renamed", live.db)

    assert update.call_count == 2  # the real store was asked
    assert files(live) == ["renamed/a.txt"]
    assert "was not updated" not in logs.text
    assert not has_collection(live)


def test_a_file_is_downloaded(live, no_vector_store):
    resource_id = add_unindexed(live, NAME)

    path, filename = ResourceService.download_resource_from_repository(
        live.ids.app, live.own_id, resource_id, "1", live.db
    )

    assert (filename, path) == (NAME, str(live.own / NAME))
    assert_untouched(live, no_vector_store)


def test_a_file_is_moved(live, no_vector_store, logs):
    folder = add_folder(live, "reports")
    resource_id = add_unindexed(live, NAME)

    ResourceService.move_resource_to_folder(resource_id, live.own_id, folder, live.db)

    assert state(live, resource_id) == (RESOURCE_STATUS_NOT_INDEXED, None, NAME, folder)
    assert files(live) == [f"reports/{NAME}"]
    assert "search metadata was not updated" not in logs.text
    assert_untouched(live, no_vector_store)


def test_a_file_is_deleted(live, no_vector_store):
    resource_id = add_unindexed(live, NAME)

    assert delete_document(live, resource_id) is True

    assert rows(live, Resource) == set()
    assert files(live) == []
    assert_untouched(live, no_vector_store)


def test_a_folder_is_renamed_and_moved(live, no_vector_store, logs):
    folder = add_folder(live, "reports")
    target = add_folder(live, "archive")
    directory_of(live, target)
    resource_id = add_unindexed(live, NAME, folder)

    FolderService.update_folder(folder, "renamed", live.db)
    FolderService.move_folder(folder, target, live.db)

    assert state(live, resource_id)[0] == RESOURCE_STATUS_NOT_INDEXED
    assert files(live) == [f"archive/renamed/{NAME}"]
    assert "was not updated" not in logs.text
    assert_untouched(live, no_vector_store)


def test_a_folder_is_deleted(live, no_vector_store, mocker):
    sweep = mocker.spy(ResourceService, "remove_late_chunks")
    folder = add_folder(live, "reports")
    sub = add_folder(live, "sub", folder)
    add_unindexed(live, NAME, folder)
    add_unindexed(live, "data.csv", sub)

    delete_folder(live, folder)

    assert rows(live, Resource) == set()
    assert files(live) == []
    sweep.assert_not_called()
    assert_untouched(live, no_vector_store)


@pytest.mark.parametrize(
    ("name", "content", "expected"),
    [
        (NAME, b"PK\x03\x04", "There is no text extraction for this file type."),
        ("clip.mp4", b"\x00\x01\x02", "There is no text extraction for this file type."),
        ("data.csv", "a;\xf1".encode("latin-1"), "Its text could not be extracted."),
        ("rows.csv", b"a,b\n1,2", "--- Content of rows.csv ---"),
    ],
)
def test_the_agent_gets_a_copy(live, no_vector_store, name, content, expected):
    folder = add_folder(live, "reports")
    add_unindexed(live, name, folder, content)
    working_dir = live.scratch / "work"
    working_dir.mkdir()
    tool = create_repository_file_tool({live.own_id: "repo"}, str(working_dir))

    answer = tool.invoke({"file": name})

    assert expected in answer
    assert (working_dir / "input" / name).read_bytes() == content
    assert_untouched(live, no_vector_store)


# ----- never indexed -----


def test_indexing_does_nothing(live, no_vector_store):
    resource_id = add_unindexed(live, "data.csv")

    SiloService.index_resource(resource_id)

    assert state(live, resource_id)[:2] == (RESOURCE_STATUS_NOT_INDEXED, None)
    assert_untouched(live, no_vector_store)


def test_reindexing_is_refused_before_any_change(live, no_vector_store):
    resource_id = add_unindexed(live, NAME)

    with pytest.raises(ConflictError, match=NOT_INDEXED_REINDEX_MSG):
        SiloService.reindex_resource(live.db.get(Resource, resource_id))

    assert state(live, resource_id)[:2] == (RESOURCE_STATUS_NOT_INDEXED, None)
    assert_untouched(live, no_vector_store)


def test_the_reindex_route_answers_409_with_the_reason(live, client, no_vector_store):
    resource_id = add_unindexed(live, NAME)
    url = f"/internal/apps/{live.ids.app}/silos/{live.silo_id}/resources/{resource_id}/reindex"

    response = client.post(url, headers=headers_for(live.ids.owner))

    assert response.status_code == 409, response.text
    assert NOT_INDEXED_REINDEX_MSG in response.text
    assert state(live, resource_id)[:2] == (RESOURCE_STATUS_NOT_INDEXED, None)
    assert_untouched(live, no_vector_store)


# ----- next to indexed files, whose guarantee stays -----


def test_only_the_indexed_files_of_a_folder_are_removed_from_the_store(live, mocker):
    folder = add_folder(live, "reports")
    indexed = add_document(live, "a.txt", folder)
    add_unindexed(live, NAME, folder)
    delete = mocker.spy(SiloService, "delete_resource")

    delete_folder(live, folder)

    assert rows(live, Resource) == set()
    removed = [call.args[0] for call in delete.call_args_list]
    assert removed == [indexed, [indexed]]  # the removal and the second one for late chunks


def test_a_down_store_still_keeps_the_indexed_file(live, mocker):
    folder = add_folder(live, "reports")
    add_unindexed(live, NAME, folder)
    indexed = add_document(live, "a.txt", folder)
    failing_store(mocker, on_call={1, 2})

    assert delete_document(live, indexed) is False
    with pytest.raises(HTTPException) as failure:
        delete_folder(live, folder)

    assert failure.value.detail == CONTENT_NOT_DELETED_MSG
    assert rows(live, Resource) == {indexed}
    assert (live.own / "reports" / "a.txt").read_text() == document_text("a.txt")


def test_removed_search_content_does_not_turn_an_unindexed_file_into_an_error(live):
    unindexed = add_unindexed(live, NAME)
    never_tracked = add_document(live, "a.txt", indexed=False)

    RepositoryRepository.mark_content_as_removed(live.db, live.own_id, "removed")

    assert state(live, unindexed)[:2] == (RESOURCE_STATUS_NOT_INDEXED, None)
    assert state(live, never_tracked)[:2] == ("error", "removed")


def test_a_file_deleted_by_another_request_meanwhile_is_not_an_error(live, mocker, logs, no_vector_store):
    resource_id = add_unindexed(live, NAME)
    check = resource_service.check_repository_is_free

    def delete_it_first(db, repository_id):
        with SessionLocal() as other:
            other.delete(other.get(Resource, resource_id))
            other.commit()
        check(db, repository_id)

    mocker.patch.object(resource_service, "check_repository_is_free", delete_it_first)

    assert delete_document(live, resource_id) is True
    assert not [record for record in logs.records if record.levelname == "ERROR"]
    assert_untouched(live, no_vector_store)


def test_chunks_written_after_a_removal_that_found_no_collection_are_removed(live):
    resource_id = add_document(live, "a.txt", indexed=False)  # no status yet, as while an upload is indexed
    written = []

    def index_it():
        assert not has_collection(live)  # what the first removal saw
        SiloService.index_resource(resource_id)
        written.extend(search(live))

    with SessionLocal() as session:
        assert ResourceService.delete_resource(resource_id, session, before_row_removal=index_it) is True

    assert written == [document_text("a.txt")]
    assert search(live) == []


# ----- deleting the repository -----


def delete_repository(live):
    live.allow_repository_delete()
    with SessionLocal() as session:
        RepositoryService.delete_repository(session.get(Repository, live.own_id), session)


def share_the_silo(live):
    """A silo that is not the repository's own is kept, and only the repository's chunks are removed."""
    live.db.get(Silo, live.silo_id).silo_type = SiloType.CUSTOM.value
    live.db.commit()


def repository_exists(live):
    with SessionLocal() as session:
        return session.get(Repository, live.own_id) is not None


def test_a_shared_silo_needs_no_store_to_delete_a_repository_without_indexed_files(live, no_vector_store):
    share_the_silo(live)
    add_unindexed(live, NAME)

    delete_repository(live)

    assert not repository_exists(live)
    assert_untouched(live, no_vector_store)


def test_a_shared_silo_is_asked_only_about_the_indexed_files(live, mocker):
    share_the_silo(live)
    add_unindexed(live, NAME)
    indexed = add_document(live, "a.txt")
    removal = mocker.spy(SiloService, "delete_chunks_of")

    delete_repository(live)

    assert [call.args[2] for call in removal.call_args_list] == [[indexed], [indexed]]  # removal and late chunks
    assert search(live) == []


def test_an_own_silo_still_needs_the_store(live, no_vector_store):
    # Content can be indexed straight into any silo through the public API, and leaves no row: the database
    # cannot tell that the collection holds nothing.
    add_unindexed(live, NAME)

    with pytest.raises(ConnectionError):
        delete_repository(live)

    assert repository_exists(live)
    assert (live.own / NAME).exists()


def test_it_is_not_an_indexing_failure():
    resources = [
        Resource(resource_id=1, uri="a.xlsx", status=RESOURCE_STATUS_NOT_INDEXED),
        Resource(resource_id=2, uri="b.txt", status="error", error_message="boom"),
    ]

    assert ResourceService.indexing_failures(resources) == [{"resource_id": 2, "filename": "b.txt", "error": "boom"}]


# ----- the APIs -----


def urls(repos):
    internal = f"/internal/apps/{repos.app.app_id}/repositories/{repos.repository.repository_id}"
    public = f"/public/v1/app/{repos.app.app_id}/resources/{repos.repository.repository_id}"
    return internal, public


@pytest.fixture
def api(owner_headers, fake_api_key):
    return {"internal": owner_headers, "public": {"X-API-KEY": fake_api_key.key}}


def unindexed_row(repos, uri, content=b"<script>alert(1)</script>"):
    resource = repos.add_resource(uri, content=content)
    resource.status = RESOURCE_STATUS_NOT_INDEXED
    repos.db.flush()
    return resource.resource_id


@pytest.mark.parametrize("api_name", ["internal", "public"])
@pytest.mark.parametrize("uri", ["informe año ñ.xlsx", "page.html", "picture.svg", "paper.pdf"])
def test_a_download_is_always_a_binary_attachment(client, db_repos, api, api_name, uri):
    resource_id = unindexed_row(db_repos, uri)
    internal, public = urls(db_repos)
    url = f"{internal}/resources/{resource_id}" if api_name == "internal" else f"{public}/{resource_id}"

    response = client.get(f"{url}/download", headers=api[api_name])

    assert response.status_code == 200, response.text
    assert response.content == b"<script>alert(1)</script>"
    assert response.headers["content-type"] == "application/octet-stream"
    assert response.headers["x-content-type-options"] == "nosniff"
    expected = f'filename="{uri}"' if quote(uri) == uri else f"filename*=utf-8''{quote(uri)}"
    assert response.headers["content-disposition"] == f"attachment; {expected}"


def test_both_apis_return_the_state_without_an_error(client, db_repos, api):
    resource_id = unindexed_row(db_repos, NAME)
    internal, public = urls(db_repos)

    listed = client.get(public, headers=api["public"])
    detail = client.get(internal, headers=api["internal"])

    assert listed.status_code == 200, listed.text
    assert detail.status_code == 200, detail.text
    for body in (listed.json(), detail.json()):
        resource = next(r for r in body["resources"] if r["resource_id"] == resource_id)
        assert (resource["status"], resource["error_message"]) == (RESOURCE_STATUS_NOT_INDEXED, None)


@pytest.mark.parametrize("status, message, pending", [
    ("error", INDEXING_UNFINISHED_MSG, True),
    ("error", "the provider refused it", False),
    ("indexed", None, False),
    (None, None, False),
])
def test_the_page_can_tell_pending_from_failed(client, db_repos, api, status, message, pending):
    resource_id = unindexed_row(db_repos, "a.txt")
    resource = db_repos.db.get(Resource, resource_id)
    resource.status, resource.error_message = status, message
    db_repos.db.flush()

    body = client.get(urls(db_repos)[0], headers=api["internal"]).json()

    assert next(r for r in body["resources"] if r["resource_id"] == resource_id)["indexing_pending"] is pending


@pytest.mark.parametrize("api_name", ["internal", "public"])
def test_uploading_a_spreadsheet_is_still_refused(client, db_repos, api, api_name):
    internal, public = urls(db_repos)
    url = f"{internal}/resources" if api_name == "internal" else public

    response = client.post(url, headers=api[api_name], files=[("files", ("new.xlsx", io.BytesIO(b"PK")))])

    assert response.status_code == (200 if api_name == "internal" else 201), response.text
    assert response.json()["created_resources"] == []
    assert "Unsupported file type: .xlsx" in response.json()["failed_files"][0]["error"]
    assert not (db_repos.own / "new.xlsx").exists()
