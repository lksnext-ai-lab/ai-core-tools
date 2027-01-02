"""AC-1 to AC-4 of agent-multi-silo-file-save through the APIs, with real folder and resource rows.

SAFETY: unsafe names are inserted straight into the database and then deleted or moved. Every case must use
the ``db_repos`` fixture (see ``tests/_repository_storage.py``), which refuses any destructive call outside
the repository under test.
"""

import pytest
from fastapi import HTTPException
from models.folder import Folder
from models.resource import Resource
from services import resource_service, silo_service
from services.resource_service import ResourceService

from tests import _repository_storage as storage
from tests._repository_storage import snapshot

db_repos = storage.db_repos  # the guarded fixture

APIS = ["internal", "public"]
INVALID_FOLDER_NAMES = ["", "   ", ".", "..", " .. ", "/", "../2", "a/b", "/abs", "a\\b", "a\x00b", "a\nb", "a\x7fb"]


def repository_url(repos, suffix=""):
    return (
        f"/internal/apps/{repos.app.app_id}/repositories/{repos.repository.repository_id}{suffix}"
    )


def public_url(repos, suffix=""):
    return f"/public/v1/app/{repos.app.app_id}/resources/{repos.repository.repository_id}{suffix}"


@pytest.fixture
def api(owner_headers, fake_api_key):
    """``name -> (headers, url of an upload, url of one resource)``."""
    return {
        "internal": (
            owner_headers,
            lambda repos: repository_url(repos, "/resources"),
            lambda repos, resource_id: repository_url(repos, f"/resources/{resource_id}"),
        ),
        "public": (
            {"X-API-KEY": fake_api_key.key},
            public_url,
            lambda repos, resource_id: public_url(repos, f"/{resource_id}"),
        ),
    }


def resource_count(repos):
    return repos.db.query(Resource).filter_by(repository_id=repos.repository.repository_id).count()


def folder_count(repos):
    return repos.db.query(Folder).filter_by(repository_id=repos.repository.repository_id).count()


class TestFoldersStoredWithUnsafeNames:
    """AC-1: deleting them removes the row and nothing outside the folder."""

    @pytest.mark.parametrize("name", ["..", ".", "../{other}", "/", "a/.."])
    def test_delete_removes_the_row_and_leaves_every_file(self, client, db_repos, owner_headers, name):
        (db_repos.own / "a").mkdir()
        (db_repos.own / "a" / "nested.txt").write_text("nested")
        folder_id = db_repos.add_folder(name.format(other=db_repos.other_id)).folder_id
        before = snapshot(db_repos, folders=True)

        response = client.delete(repository_url(db_repos, f"/folders/{folder_id}"), headers=owner_headers)

        assert response.status_code == 200, response.text
        db_repos.db.expire_all()
        assert db_repos.db.get(Folder, folder_id) is None
        assert snapshot(db_repos, folders=True) == before

    def test_delete_of_an_ordinary_folder_removes_it_from_disk(self, client, db_repos, owner_headers):
        folder_id = db_repos.add_folder("docs").folder_id

        (db_repos.own / "docs" / "inner.txt").unlink()  # it has no row, so it would stay
        response = client.delete(repository_url(db_repos, f"/folders/{folder_id}"), headers=owner_headers)

        assert response.status_code == 200, response.text
        assert not (db_repos.own / "docs").exists()
        assert (db_repos.own / "keep.txt").exists()
        assert (db_repos.other / "docs" / "inner.txt").exists()


class TestFolderNamesThroughTheApi:
    """AC-2: an invalid new folder name is a 4xx and changes nothing."""

    @pytest.mark.parametrize("name", INVALID_FOLDER_NAMES)
    def test_create(self, client, db_repos, owner_headers, name):
        before = snapshot(db_repos, folders=True)

        response = client.post(
            repository_url(db_repos, "/folders/"), json={"name": name}, headers=owner_headers
        )

        assert response.status_code == 400, response.text
        assert folder_count(db_repos) == 0
        assert snapshot(db_repos, folders=True) == before

    @pytest.mark.parametrize("name", INVALID_FOLDER_NAMES)
    def test_rename(self, client, db_repos, owner_headers, name):
        folder_id = db_repos.add_folder("docs").folder_id
        before = snapshot(db_repos, folders=True)

        response = client.put(
            repository_url(db_repos, f"/folders/{folder_id}"), json={"name": name}, headers=owner_headers
        )

        assert response.status_code == 400, response.text
        db_repos.db.expire_all()
        assert db_repos.db.get(Folder, folder_id).name == "docs"
        assert snapshot(db_repos, folders=True) == before

    def test_a_valid_name_is_accepted_by_both(self, client, db_repos, owner_headers):
        created = client.post(
            repository_url(db_repos, "/folders/"), json={"name": "Informes"}, headers=owner_headers
        )
        assert created.status_code == 201, created.text
        folder_id = created.json()["folder"]["folder_id"]

        renamed = client.put(
            repository_url(db_repos, f"/folders/{folder_id}"), json={"name": "Actas"}, headers=owner_headers
        )

        assert renamed.status_code == 200, renamed.text
        assert renamed.json()["folder"]["name"] == "Actas"


class TestUnsafeUploadFileName:
    """AC-2: an upload named like a path writes nothing outside the target folder."""

    @pytest.fixture(autouse=True)
    def no_indexing(self, mocker):
        mocker.patch.object(resource_service.SiloService, "index_resource")

    @pytest.mark.parametrize("folder_name", [None, "docs"])
    @pytest.mark.parametrize("name", ["../{other}/x.pdf", "../x.pdf", "../../x.pdf"])
    @pytest.mark.parametrize("api_name", APIS)
    def test_is_refused_per_file(self, client, db_repos, api, api_name, name, folder_name):
        headers, upload_url, _ = api[api_name]
        name = name.format(other=db_repos.other_id)
        data = {"folder_id": str(db_repos.add_folder(folder_name).folder_id)} if folder_name else {}
        before = snapshot(db_repos, folders=True)

        response = client.post(
            upload_url(db_repos),
            files=[("files", (name, b"evil", "application/pdf")), ("files", ("ok.pdf", b"ok", "application/pdf"))],
            data=data,
            headers=headers,
        )

        assert response.status_code in (200, 201), response.text
        body = response.json()
        # The server got the name as sent: the refusal is its own, not the client's clean-up.
        assert [failed["filename"] for failed in body["failed_files"]] == [name]
        assert [created["uri"] for created in body["created_resources"]] == ["ok.pdf"]
        written = f"{db_repos.own_id}/{folder_name}/ok.pdf" if folder_name else f"{db_repos.own_id}/ok.pdf"
        assert snapshot(db_repos, folders=True) == {**before, written: b"ok"}
        assert not list(db_repos.base.parent.rglob("x.pdf"))
        assert resource_count(db_repos) == 1


class TestUploadFileNameWithControlCharacters:
    """AC-2: HTTP clients percent-encode control characters, so the multipart body is written by hand."""

    @pytest.fixture(autouse=True)
    def no_indexing(self, mocker):
        mocker.patch.object(resource_service.SiloService, "index_resource")

    @pytest.mark.parametrize("name", ["a\x00b.txt", "a\x7fb.txt"])
    @pytest.mark.parametrize("api_name", APIS)
    def test_is_refused_per_file(self, client, db_repos, api, api_name, name):
        headers, upload_url, _ = api[api_name]
        body = b"".join(
            b'--XX\r\nContent-Disposition: form-data; name="files"; filename="%s"\r\n\r\n%s\r\n' % part
            for part in ((name.encode(), b"evil"), (b"ok.txt", b"ok"))
        )
        before = snapshot(db_repos, folders=True)

        response = client.post(
            upload_url(db_repos),
            content=body + b"--XX--\r\n",
            headers={**headers, "Content-Type": "multipart/form-data; boundary=XX"},
        )

        assert response.status_code in (200, 201), response.text
        result = response.json()
        assert [failed["filename"] for failed in result["failed_files"]] == [name]
        assert [created["uri"] for created in result["created_resources"]] == ["ok.txt"]
        assert snapshot(db_repos, folders=True) == {**before, f"{db_repos.own_id}/ok.txt": b"ok"}
        assert resource_count(db_repos) == 1


    @pytest.mark.parametrize("api_name", APIS)
    def test_a_line_break_is_refused_by_the_multipart_parser(self, client, db_repos, api, api_name):
        headers, upload_url, _ = api[api_name]
        before = snapshot(db_repos, folders=True)

        response = client.post(
            upload_url(db_repos),
            content=b'--XX\r\nContent-Disposition: form-data; name="files"; filename="a\nb.txt"\r\n\r\nevil\r\n--XX--\r\n',
            headers={**headers, "Content-Type": "multipart/form-data; boundary=XX"},
        )

        assert response.status_code == 400, response.text
        assert snapshot(db_repos, folders=True) == before
        assert resource_count(db_repos) == 0


class TestSeedingTheOtherRepository:
    def test_a_resource_of_the_other_repository_can_be_created_with_its_file(self, db_repos):
        resource = db_repos.add_resource("theirs.txt", repository=db_repos.other_repository, content=b"theirs")

        assert resource.repository_id == db_repos.other_id
        assert (db_repos.other / "theirs.txt").read_bytes() == b"theirs"


class TestResourceWithUnsafeStoredUri:
    """AC-3: no download or move; deleting removes the row only."""

    @pytest.fixture
    def unsafe_id(self, db_repos):
        return db_repos.add_resource(f"../{db_repos.other_id}/keep.txt").resource_id

    @pytest.mark.parametrize("api_name", APIS)
    def test_download_is_refused(self, client, db_repos, api, api_name, unsafe_id):
        headers, _, resource_url = api[api_name]
        safe_id = db_repos.add_resource("keep.txt").resource_id

        safe = client.get(resource_url(db_repos, f"{safe_id}/download"), headers=headers)
        unsafe = client.get(resource_url(db_repos, f"{unsafe_id}/download"), headers=headers)

        assert safe.status_code == 200, safe.text
        assert safe.content == f"original {db_repos.own_id}".encode()
        assert unsafe.status_code == 404, unsafe.text
        assert f"original {db_repos.other_id}".encode() not in unsafe.content

    def test_move_is_refused(self, db_repos, unsafe_id, mocker):
        mocker.patch.object(silo_service.SiloService, "update_resource_metadata")
        repository_id = db_repos.repository.repository_id
        folder_id = db_repos.add_folder("docs").folder_id
        safe_id = db_repos.add_resource("keep.txt").resource_id
        db_repos.db.commit()  # the refusal rolls the move's transaction back
        before = snapshot(db_repos, folders=True)

        with pytest.raises(HTTPException) as exc:
            ResourceService.move_resource_to_folder(unsafe_id, repository_id, folder_id, db_repos.db)

        assert exc.value.status_code == 400
        assert snapshot(db_repos, folders=True) == before
        assert db_repos.db.get(Resource, unsafe_id).folder_id is None
        # Positive control: the same move of a safe resource works.
        ResourceService.move_resource_to_folder(safe_id, repository_id, folder_id, db_repos.db)
        assert (db_repos.own / "docs" / "keep.txt").exists()

    @pytest.mark.parametrize("api_name", APIS)
    def test_delete_removes_the_row_only(self, client, db_repos, api, api_name, unsafe_id, mocker):
        headers, _, resource_url = api[api_name]
        unindex = mocker.patch.object(resource_service.SiloService, "delete_resource")
        before = snapshot(db_repos, folders=True)

        response = client.delete(resource_url(db_repos, unsafe_id), headers=headers)

        assert response.status_code == 200, response.text
        db_repos.db.expire_all()
        assert db_repos.db.get(Resource, unsafe_id) is None
        assert snapshot(db_repos, folders=True) == before
        assert unindex.call_count == 2  # before and after the row is removed


class TestExistingFolderNameWithSeparator:
    """AC-4: a folder stored as ``HR/2024`` before names were validated keeps working."""

    @pytest.fixture
    def stored(self, db_repos):
        folder = db_repos.add_folder("HR/2024")
        resource = db_repos.add_resource("policy.pdf", folder=folder, content=b"hr policy")
        return folder.folder_id, resource.resource_id

    def test_lists_its_files(self, client, db_repos, api, stored):
        folder_id, resource_id = stored
        owner, _, _ = api["internal"]
        key, list_url, _ = api["public"]

        repository = client.get(repository_url(db_repos), headers=owner)
        folder = client.get(repository_url(db_repos, f"/folders/{folder_id}"), headers=owner)
        public = client.get(list_url(db_repos), headers=key)

        assert repository.status_code == 200, repository.text
        assert [(f["folder_id"], f["name"]) for f in repository.json()["folders"]] == [(folder_id, "HR/2024")]
        assert [r["resource_id"] for r in repository.json()["resources"]] == [resource_id]
        assert folder.status_code == 200, folder.text
        assert [r["uri"] for r in folder.json()["folder"]["resources"]] == ["policy.pdf"]
        assert public.status_code == 200, public.text
        assert [r["resource_id"] for r in public.json()["resources"]] == [resource_id]

    @pytest.mark.parametrize("api_name", APIS)
    def test_downloads_its_files(self, client, db_repos, api, api_name, stored):
        headers, _, resource_url = api[api_name]
        _, resource_id = stored

        response = client.get(resource_url(db_repos, f"{resource_id}/download"), headers=headers)

        assert response.status_code == 200, response.text
        assert response.content == b"hr policy"
