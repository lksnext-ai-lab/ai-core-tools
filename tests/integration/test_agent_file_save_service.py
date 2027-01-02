"""Saving a conversation's file into a repository (FR-15 to FR-18, FR-22, NFR-1, NFR-4).

Every test runs on the guarded storage of ``tests/_repository_storage.py`` with committed rows, because the
service opens its own sessions. ``TMP_BASE_FOLDER`` (uploads, workspaces, replay markers) is in the test's
scratch directory. Uploads and generated files are registered by the real ``FileManagementService``.
"""

import asyncio
import hashlib
import io
import json
import logging
import os
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import fields
from types import SimpleNamespace

import pytest
from db.database import SessionLocal
from models.agent import Agent, AgentSilo
from models.app import App
from models.folder import Folder
from models.repository import PLAYGROUND_MEDIA_REPO_TYPE, Repository
from models.resource import RESOURCE_STATUS_NOT_INDEXED, Resource
from models.silo import Silo, SiloType
from services import agent_file_save_service as service
from services import bulkheads, resource_service, silo_service
from services.agent_file_save_service import (
    LocalCopies,
    SaveError,
    SaveErrorCode,
    SaveOutcome,
    SaveRequest,
    name_to_fetch,
    save_file,
)
from services.file_management_service import FileManagementService
from services.folder_service import FolderService
from services.repository_storage import repository_lock, set_folder_deletions_running
from sqlalchemy.exc import OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from starlette.datastructures import UploadFile
from utils.error_handlers import ConflictError
from utils.service_lifecycle import ServiceRetiredError

from tests.factories import AgentFactory, AppFactory, SiloFactory, configure_factories
from tests.integration import test_repository_deleted_content as content
from tests.integration.test_repository_deleted_content import rows, search

live = content.live  # committed rows on guarded storage

CONVERSATION = 41
OTHER_CONVERSATION = 42
USER = 7
WORDS = b"some words, long enough to be indexed"  # shorter chunks are discarded


@pytest.fixture
def world(live, monkeypatch):
    """An agent with "save files" on for the repository of ``live``."""
    tmp = live.scratch / "tmp"
    monkeypatch.setenv("TMP_BASE_FOLDER", str(tmp))
    configure_factories(live.db)
    agent = AgentFactory(app=live.db.get(App, live.ids.app), name="Writer", ai_service=None)
    live.db.add(AgentSilo(agent_id=agent.agent_id, silo_id=live.silo_id, can_save_files=True))
    live.db.commit()
    made = SimpleNamespace(
        live=live, db=live.db, tmp=tmp, agent_id=agent.agent_id, agents=[agent.agent_id], repositories=[], silos=[],
        apps=[], user={"user_id": USER, "app_id": live.ids.app},
    )
    yield made
    live.db.rollback()
    live.db.query(AgentSilo).filter(AgentSilo.agent_id.in_(made.agents)).delete()
    live.db.query(Agent).filter(Agent.agent_id.in_(made.agents)).delete()
    for repository_id in made.repositories:
        live.db.query(Resource).filter(Resource.repository_id == repository_id).delete()
        live.db.query(Folder).filter(Folder.repository_id == repository_id).delete()
        live.db.query(Repository).filter(Repository.repository_id == repository_id).delete()
    live.db.query(Silo).filter(Silo.silo_id.in_(made.silos)).delete()
    for app in made.apps:
        live.db.delete(app)
    live.db.commit()


@pytest.fixture
def logs(caplog):
    """``caplog`` on the service's logger, which does not propagate to the root one."""
    logger = logging.getLogger(service.__name__)
    logger.addHandler(caplog.handler)
    caplog.set_level(logging.INFO, logger=service.__name__)
    yield caplog
    logger.removeHandler(caplog.handler)


# ----- helpers -----


def working_dir(world, conversation=CONVERSATION, user=None):
    if conversation is not None:
        return world.tmp / "conversations" / str(conversation)
    user = world.user if user is None else user
    key = FileManagementService()._get_session_key(world.agent_id, user, None)
    return world.tmp / "persistent" / key


def generated(world, name, data=b"generated", conversation=CONVERSATION, user=None):
    output = working_dir(world, conversation, user) / "output"
    output.mkdir(parents=True, exist_ok=True)
    (output / name).write_bytes(data)
    return output / name


def register_outputs(world, conversation=CONVERSATION, user=None):
    refs = asyncio.run(FileManagementService().sync_output_files(
        working_dir=str(working_dir(world, conversation, user) / "output"), agent_id=world.agent_id,
        user_context=world.user if user is None else user,
        conversation_id=None if conversation is None else str(conversation),
    ))
    return {ref.filename: ref.file_id for ref in refs}


def upload(world, name, data=b"uploaded", conversation=CONVERSATION, user=None, memory=True):
    """Register an upload as a chat request does; returns its file id."""
    ref = asyncio.run(FileManagementService().upload_file(
        UploadFile(file=io.BytesIO(data), filename=name), agent_id=world.agent_id,
        user_context=world.user if user is None else user, conversation_id=conversation, has_memory=memory,
    ))
    return ref.file_id


def request_for(world, file, **overrides):
    conversation = overrides.get("conversation_id", CONVERSATION)
    user = overrides.get("user_context", world.user)
    values = {
        "agent_id": world.agent_id, "app_id": world.live.ids.app, "user_context": user,
        "conversation_id": conversation,
        "working_dir": str(working_dir(world, conversation, user)), "file": file,
        "preexisting_output_files": frozenset(), "local_copies": LocalCopies.CURRENT,
    }
    values.update(overrides)
    return SaveRequest(**values)


def save(world, file, **overrides):
    return asyncio.run(save_file(request_for(world, file, **overrides)))


def refused(world, file, code, **overrides):
    before = stored(world)
    with pytest.raises(SaveError) as error:
        save(world, file, **overrides)
    assert error.value.code == code, str(error.value)
    assert stored(world) == before
    message = str(error.value)
    assert str(world.tmp) not in message and str(world.live.base) not in message
    return message


def stored(world):
    """Every file of the repository under test, and its rows."""
    own = world.live.own
    found = {p.relative_to(own).as_posix(): p.read_bytes() for p in own.rglob("*") if p.is_file()}
    return found, rows(world.live, Resource)


def content_of(world, result):
    return (world.live.base / str(result.repository_id) / result.path).read_bytes()


def row_of(result):
    with SessionLocal() as db:
        resource = db.get(Resource, result.resource_id)
        return resource and SimpleNamespace(
            uri=resource.uri, name=resource.name, type=resource.type, status=resource.status,
            error=resource.error_message, folder_id=resource.folder_id,
        )


def folder_of_agent(world):
    return f"agent-output/{world.agent_id}-Writer"


def set_saving(world, value, silo_id=None):
    with SessionLocal() as db:
        db.get(AgentSilo, (world.agent_id, silo_id or world.live.silo_id)).can_save_files = value
        db.commit()


def add_target(world, name, *, app_id=None, silo_app_id=None, repository_type="repo", silo=True, silo_id=None):
    """Another repository with "save files" on; its silo is new unless ``silo_id`` is given."""
    app_id = app_id or world.live.ids.app
    if silo_id is None:
        configure_factories(world.db)
        app = world.db.get(App, silo_app_id or app_id)
        silo_id = SiloFactory(app=app, silo_type=SiloType.REPO.value).silo_id
        world.silos.append(silo_id)
        world.db.add(AgentSilo(agent_id=world.agent_id, silo_id=silo_id, position=1, can_save_files=True))
    repository = Repository(name=name, app_id=app_id, silo_id=silo_id, type=repository_type, status="active")
    world.db.add(repository)
    world.db.commit()
    world.repositories.append(repository.repository_id)
    # Its directory resolves into the scratch one, which the storage guard lets the code under test write to.
    directory = world.live.scratch / f"repository-{repository.repository_id}"
    directory.mkdir()
    (world.live.base / str(repository.repository_id)).symlink_to(directory, target_is_directory=True)
    return repository.repository_id


# ----- saving -----


def test_an_upload_is_saved_in_the_agents_folder_and_found_by_search(world, logs):
    upload(world, "notes.txt", b"searchable words of the notes")

    result = save(world, "notes.txt", tool_call_id="call-1")

    assert result.outcome == SaveOutcome.SEARCHABLE
    assert (result.repository_id, result.repository_name) == (world.live.own_id, "repo")
    assert result.path == f"{folder_of_agent(world)}/notes.txt"
    assert not result.replayed and not result.last_delivered_version
    assert content_of(world, result) == b"searchable words of the notes"
    row = row_of(result)
    assert (row.uri, row.name, row.type, row.status, row.error) == ("notes.txt", "notes", ".txt", "indexed", None)
    assert search(world.live) == ["searchable words of the notes"]
    saved = [r for r in logs.records if r.levelno == logging.INFO and r.name == service.__name__]
    assert [r.getMessage() for r in saved] == [
        f"Agent {world.agent_id} saved a file: repository={world.live.own_id} resource={result.resource_id}"
    ]
    assert "searchable words" not in logs.text


@pytest.mark.parametrize("reference", ["chart.png", "output/chart.png", "  chart.png "])
def test_a_generated_file_of_this_turn_is_saved(world, reference):
    generated(world, "chart.png")

    result = save(world, reference)

    assert (result.path, content_of(world, result)) == (f"{folder_of_agent(world)}/chart.png", b"generated")


def test_a_generated_file_of_an_earlier_turn_counts_once_and_is_found_by_id(world):
    generated(world, "data.csv")
    file_id = register_outputs(world)["data.csv"]

    first = save(world, "data.csv", preexisting_output_files={"data.csv"})
    second = save(world, file_id)

    assert (first.path, second.path) == (
        f"{folder_of_agent(world)}/data.csv", f"{folder_of_agent(world)}/data-2.csv"
    )
    assert content_of(world, second) == b"generated"


def test_the_ephemeral_upload_of_a_turn_is_found_beside_a_registered_output(world):
    generated(world, "old.csv")
    register_outputs(world)  # creates the persistent session directory, which hides ephemeral uploads elsewhere
    upload(world, "notes.csv", memory=False)

    assert content_of(world, save(world, "notes.csv")) == b"uploaded"


def test_a_first_turn_upload_made_before_the_conversation_existed(world):
    file_id = upload(world, "first.csv", conversation=None, memory=False)

    assert content_of(world, save(world, "first.csv", turn_upload_ids=[file_id])) == b"uploaded"
    refused(world, "first.csv", SaveErrorCode.NOT_FOUND)  # not attached to this turn


# ----- whose files -----


@pytest.mark.parametrize(
    "owner",
    [
        {"conversation": OTHER_CONVERSATION},
        {"user": {"user_id": 8}},
        {"user": {"user_id": "apikey_0123456789abcdef"}},
        {"user": {"user_id": 8}, "conversation": None, "memory": False},
    ],
)
def test_a_file_of_somebody_else_is_answered_like_one_that_does_not_exist(world, owner):
    if "user" in owner:
        owner["user"]["app_id"] = world.live.ids.app
    file_id = upload(world, "secret.csv", **owner)

    unknown = refused(world, "nothing.csv", SaveErrorCode.NOT_FOUND)
    assert refused(world, "secret.csv", SaveErrorCode.NOT_FOUND) == unknown
    assert refused(world, file_id, SaveErrorCode.NOT_FOUND) == unknown
    assert refused(world, file_id, SaveErrorCode.NOT_FOUND, turn_upload_ids=[file_id]) == unknown


def test_a_generated_file_of_another_conversation_is_not_found(world):
    generated(world, "secret.csv", conversation=OTHER_CONVERSATION)
    file_id = register_outputs(world, OTHER_CONVERSATION)["secret.csv"]

    refused(world, "secret.csv", SaveErrorCode.NOT_FOUND)
    refused(world, file_id, SaveErrorCode.NOT_FOUND)


@pytest.mark.parametrize(
    "reference",
    [
        "/etc/passwd", "../notes.txt", "docs/notes.txt", "output/../x.txt", "..", ".", "", "output/", "a\x00b.txt",
        "a\nb.txt", "a\\b.txt", "https://example.com/x.txt", "bad\udcff.txt",
    ],
)
def test_a_path_or_url_is_refused_with_a_warning(world, logs, reference):
    refused(world, reference, SaveErrorCode.INVALID_NAME)

    warnings = [r.getMessage() for r in logs.records if r.levelno == logging.WARNING]
    assert warnings and f"agent={world.agent_id}, conversation={CONVERSATION}" in warnings[0]


def test_a_symlink_in_output_is_refused(world, logs):
    secret = generated(world, "secret.csv", b"private", conversation=OTHER_CONVERSATION)
    generated(world, "other.csv")
    (working_dir(world) / "output" / "link.csv").symlink_to(secret)

    refused(world, "link.csv", SaveErrorCode.INVALID_NAME)

    assert "Refused an unsafe path" in logs.text and "private" not in logs.text


def test_a_symlinked_output_folder_or_a_pipe_is_refused(world):
    generated(world, "secret.csv", conversation=OTHER_CONVERSATION)
    working_dir(world).mkdir(parents=True)
    (working_dir(world) / "output").symlink_to(working_dir(world, OTHER_CONVERSATION) / "output")

    refused(world, "secret.csv", SaveErrorCode.INVALID_NAME)

    os.mkfifo(working_dir(world, OTHER_CONVERSATION) / "output" / "pipe.csv")
    refused(world, "pipe.csv", SaveErrorCode.INVALID_NAME, conversation_id=OTHER_CONVERSATION)


def test_a_record_that_points_into_another_conversation_is_not_followed(world, logs):
    generated(world, "secret.csv", b"private", conversation=OTHER_CONVERSATION)
    file_id = upload(world, "mine.csv")
    key = FileManagementService()._get_session_key(world.agent_id, world.user, str(CONVERSATION))
    sidecar = world.tmp / "persistent" / key / f"{file_id}.json"
    sidecar.write_text(
        sidecar.read_text().replace(f"conversations/{CONVERSATION}/mine.csv",
                                    f"conversations/{OTHER_CONVERSATION}/output/secret.csv")
    )

    refused(world, file_id, SaveErrorCode.NOT_FOUND)

    assert "points outside its session" in logs.text


def test_several_different_files_with_one_name_are_listed(world):
    file_id = upload(world, "report.csv")
    generated(world, "report.csv")

    message = refused(world, "report.csv", SaveErrorCode.AMBIGUOUS)

    assert f"report.csv (uploaded file, id {file_id})" in message
    assert "output/report.csv (generated file)" in message
    assert content_of(world, save(world, file_id)) == b"uploaded"
    assert content_of(world, save(world, "output/report.csv")) == b"generated"


# ----- turns without a conversation -----


def test_without_a_conversation_only_this_turns_files_are_saved(world):
    earlier_upload = upload(world, "earlier.csv", conversation=None, memory=False)
    mine = upload(world, "mine.csv", conversation=None, memory=False)
    generated(world, "old.csv", conversation=None)
    old_id = register_outputs(world, None)["old.csv"]
    generated(world, "new.csv", conversation=None)
    turn = {"conversation_id": None, "turn_upload_ids": [mine, old_id], "preexisting_output_files": {"old.csv"}}

    assert content_of(world, save(world, "mine.csv", **turn)) == b"uploaded"
    assert content_of(world, save(world, "new.csv", **turn)) == b"generated"
    for reference in ("earlier.csv", earlier_upload, "old.csv", "output/old.csv", old_id):
        refused(world, reference, SaveErrorCode.NOT_FOUND, **turn)


def test_uploads_of_one_name_without_a_conversation_keep_their_own_content(world):
    first = upload(world, "data.csv", b"one", conversation=None, memory=False)
    second = upload(world, "data.csv", b"two", conversation=None, memory=False)
    turn = {"conversation_id": None, "turn_upload_ids": [first, second]}

    refused(world, "data.csv", SaveErrorCode.AMBIGUOUS, **turn)

    assert content_of(world, save(world, first, **turn)) == b"one"
    assert content_of(world, save(world, second, **turn)) == b"two"


@pytest.mark.parametrize("field", ["file_id", "file_path"])
def test_a_record_with_the_id_or_the_folder_of_another_upload_is_not_used(world, field):
    other = upload(world, "other.csv", b"other", conversation=None, memory=False)
    mine = upload(world, "mine.csv", b"mine", conversation=None, memory=False)
    session = world.tmp / "ephemeral" / FileManagementService()._get_session_key(world.agent_id, world.user, None)
    record, others = (json.loads((session / f"{file_id}.json").read_text()) for file_id in (mine, other))
    (session / f"{mine}.json").write_text(json.dumps({**record, field: others[field]}))

    refused(world, mine, SaveErrorCode.NOT_FOUND, conversation_id=None, turn_upload_ids=[mine])


@pytest.mark.parametrize("user", [{}, {"api_key_id": 3, "source": "mcp"}, None, {"user_id": "anonymous"}])
def test_an_unidentified_caller_cannot_save_from_the_shared_workspace(world, user):
    generated(world, "shared.csv", conversation=None, user=user or {})
    turn = {"conversation_id": None, "user_context": user, "working_dir": str(working_dir(world, None, user or {}))}

    message = refused(world, "shared.csv", SaveErrorCode.NOT_FOUND, **turn)

    assert "unidentified caller" in message
    assert refused(world, "nothing.csv", SaveErrorCode.NOT_FOUND, **turn) == message  # says nothing of the files
    fetched = fetched_copy(world, "shared.csv")
    refused(world, "shared.csv", SaveErrorCode.NOT_FOUND, fetched_path=fetched, **turn)


def test_an_unidentified_caller_with_a_conversation_can_save_generated_files(world):
    user = {"source": "mcp"}
    generated(world, "mine.csv", user=user)

    assert content_of(world, save(world, "mine.csv", user_context=user)) == b"generated"


# ----- the fetched copy and what is known about local copies -----


def fetched_copy(world, name, data=b"fetched now"):
    staging = world.live.scratch / "staging"
    staging.mkdir(exist_ok=True)
    (staging / name).write_bytes(data)
    return str(staging / name)


def test_a_fetched_copy_replaces_the_local_generated_one(world):
    generated(world, "report.csv", b"old version")
    register_outputs(world)
    fetched = fetched_copy(world, "report.csv")

    result = save(world, "output/report.csv", fetched_path=fetched, local_copies=LocalCopies.UNVERIFIED)

    assert (content_of(world, result), result.last_delivered_version) == (b"fetched now", False)


def test_a_fetched_copy_and_an_upload_of_the_same_name_are_listed(world):
    file_id = upload(world, "report.csv")
    fetched = fetched_copy(world, "report.csv")

    refused(world, "report.csv", SaveErrorCode.AMBIGUOUS, fetched_path=fetched)

    assert content_of(world, save(world, file_id, local_copies=LocalCopies.UNVERIFIED)) == b"uploaded"


@pytest.mark.parametrize("case", ["another name", "symlink"])
def test_a_fetched_path_that_is_not_the_asked_file_is_refused(world, case):
    fetched = fetched_copy(world, "report.csv")
    if case == "another name":
        fetched = fetched_copy(world, "other.csv")
    else:
        os.unlink(fetched)
        os.symlink(generated(world, "report.csv", b"private", conversation=OTHER_CONVERSATION), fetched)
    code = SaveErrorCode.INVALID_NAME if case == "symlink" else SaveErrorCode.FAILED

    refused(world, "report.csv", code, fetched_path=fetched)


def test_the_strictest_case_is_the_default():
    default = next(f.default for f in fields(SaveRequest) if f.name == "local_copies")
    assert default == LocalCopies.UNVERIFIED


@pytest.mark.parametrize("registered", [False, True])
@pytest.mark.parametrize("reference", ["report.csv", "output/report.csv"])
def test_generated_files_are_refused_when_the_sandbox_could_not_be_checked(world, registered, reference):
    generated(world, "report.csv")
    if registered:
        file_id = register_outputs(world)["report.csv"]
        refused(world, file_id, SaveErrorCode.UNVERIFIED_VERSION, local_copies=LocalCopies.UNVERIFIED)

    message = refused(world, reference, SaveErrorCode.UNVERIFIED_VERSION, local_copies=LocalCopies.UNVERIFIED)

    assert "Could not check the current version" in message and "Try again" in message


def test_an_upload_is_saved_only_by_id_when_the_sandbox_could_not_be_checked(world):
    file_id = upload(world, "mine.csv")
    unverified = {"local_copies": LocalCopies.UNVERIFIED}

    message = refused(world, "mine.csv", SaveErrorCode.UNVERIFIED_VERSION, **unverified)
    assert f"'mine.csv' (id {file_id})" in message
    refused(world, "output/mine.csv", SaveErrorCode.UNVERIFIED_VERSION, **unverified)
    result = save(world, file_id, **unverified)

    assert (content_of(world, result), result.last_delivered_version) == (b"uploaded", False)
    # No generated file is named by an upload's id, so the prefix changes nothing.
    assert content_of(world, save(world, f"output/{file_id}", **unverified)) == b"uploaded"


def test_an_upload_and_a_generated_file_of_one_name_when_the_sandbox_could_not_be_checked(world):
    file_id = upload(world, "report.csv")
    generated(world, "report.csv")

    message = refused(world, "report.csv", SaveErrorCode.UNVERIFIED_VERSION, local_copies=LocalCopies.UNVERIFIED)

    assert f"id {file_id}" in message


@pytest.mark.parametrize("reference", ["nothing.csv", "0f0f0f0f-0000-0000-0000-000000000000", "link.csv"])
def test_nothing_usable_is_answered_as_unverified_not_as_missing(world, reference):
    (working_dir(world) / "output").mkdir(parents=True)
    (working_dir(world) / "output" / "link.csv").symlink_to(working_dir(world) / "elsewhere")

    refused(world, reference, SaveErrorCode.UNVERIFIED_VERSION, local_copies=LocalCopies.UNVERIFIED)


@pytest.mark.parametrize(
    "copies, last_delivered", [(LocalCopies.CURRENT, False), (LocalCopies.LAST_DELIVERED, True)]
)
def test_the_result_says_when_the_last_delivered_version_was_saved(world, copies, last_delivered):
    generated(world, "report.csv")
    upload(world, "mine.csv")

    result = save(world, "report.csv", local_copies=copies, tool_call_id="call-1")

    assert (content_of(world, result), result.last_delivered_version) == (b"generated", last_delivered)
    replay = save(world, "report.csv", local_copies=LocalCopies.UNVERIFIED, tool_call_id="call-1")
    assert (replay.replayed, replay.last_delivered_version) == (True, last_delivered)
    assert save(world, "mine.csv", local_copies=copies).last_delivered_version is False


# ----- target -----


@pytest.mark.parametrize("how", ["off", "detached"])
def test_nothing_is_saved_when_the_setting_is_off_or_the_silo_detached(world, how):
    upload(world, "a.csv")
    if how == "off":
        set_saving(world, False)
    else:
        world.db.query(AgentSilo).filter(AgentSilo.agent_id == world.agent_id).delete()
        world.db.commit()

    refused(world, "a.csv", SaveErrorCode.NOT_ENABLED)


def test_the_setting_is_checked_again_before_writing(world, mocker):
    upload(world, "a.csv")
    checked_name = service._checked_name

    def turn_off_meanwhile(name):
        set_saving(world, False)
        return checked_name(name)

    mocker.patch.object(service, "_checked_name", side_effect=turn_off_meanwhile)

    assert "no longer enabled" in refused(world, "a.csv", SaveErrorCode.NOT_ENABLED)
    assert not (world.live.own / "agent-output").exists()


@pytest.mark.parametrize("case", ["silo of another app", "repository of another app", "temporary repository"])
def test_a_repository_outside_the_agents_app_or_temporary_is_never_a_target(world, case):
    upload(world, "a.csv")
    set_saving(world, False)
    configure_factories(world.db)
    other_app = AppFactory()
    world.db.commit()
    world.apps.append(other_app)
    if case == "silo of another app":
        add_target(world, "foreign", silo_app_id=other_app.app_id)
    elif case == "repository of another app":
        add_target(world, "foreign", app_id=other_app.app_id, silo_app_id=world.live.ids.app)
    else:
        add_target(world, "_playground_1_x", repository_type=PLAYGROUND_MEDIA_REPO_TYPE)

    refused(world, "a.csv", SaveErrorCode.NOT_ENABLED)


@pytest.mark.parametrize("same_silo", [False, True])
def test_with_two_repositories_one_must_be_chosen(world, same_silo):
    upload(world, "a.csv")
    second = add_target(world, "Legal", silo_id=world.live.silo_id if same_silo else None)

    for choice in (None, "unknown"):
        with pytest.raises(SaveError) as error:
            save(world, "a.csv", repository=choice)
        assert error.value.code == SaveErrorCode.CHOOSE_REPOSITORY
        message = str(error.value)
        assert f"'repo' (id {world.live.own_id})" in message and f"'Legal' (id {second})" in message
    assert rows(world.live, Resource) == set()

    assert save(world, "a.csv", repository="legal").repository_id == second
    assert save(world, "a.csv", repository=str(world.live.own_id)).repository_id == world.live.own_id
    assert save(world, "a.csv", repository=second).repository_id == second


def test_a_wrong_choice_is_not_replaced_by_the_only_repository(world):
    upload(world, "a.csv")

    refused(world, "a.csv", SaveErrorCode.CHOOSE_REPOSITORY, repository="Legal")


# ----- folder -----


def test_the_same_name_twice_gives_two_files(world):
    upload(world, "a.csv")

    first, second = save(world, "a.csv"), save(world, "a.csv")

    assert (first.path, second.path) == (f"{folder_of_agent(world)}/a.csv", f"{folder_of_agent(world)}/a-2.csv")
    assert row_of(first).folder_id == row_of(second).folder_id


def test_two_saves_at_once_share_the_folder_and_keep_both_files(world):
    upload(world, "a.csv")

    first, second = world.live.run_in_threads(lambda: save(world, "a.csv"), lambda: save(world, "a.csv"))

    assert sorted([first.path, second.path]) == [
        f"{folder_of_agent(world)}/a-2.csv", f"{folder_of_agent(world)}/a.csv"
    ]
    assert len(rows(world.live, Folder)) == 2


def test_a_renamed_agent_keeps_its_folder(world):
    upload(world, "a.csv")
    first = save(world, "a.csv")
    world.db.get(Agent, world.agent_id).name = "Renamed"
    world.db.commit()

    # The conversation's files are keyed by the agent id, not its name.
    assert save(world, "a.csv").path.startswith(first.path.rsplit("/", 1)[0] + "/")


@pytest.mark.parametrize(
    "agent_name, folder",
    [("../x", ".._x"), ("..", ".."), ("a/b\\c\n", "a_b_c_"), ("   ", "agent"), ("ñ" * 90, "ñ" * 50)],
)
def test_the_agent_name_is_cleaned_into_one_folder_name(world, agent_name, folder):
    world.db.get(Agent, world.agent_id).name = agent_name
    world.db.commit()
    upload(world, "a.csv")

    result = save(world, "a.csv")

    assert result.path == f"agent-output/{world.agent_id}-{folder}/a.csv"
    assert (world.live.own / result.path).is_file()


@pytest.mark.parametrize("change", ["renamed", "moved", "deleted", "root renamed"])
def test_the_folder_is_made_again_after_an_editor_changes_it(world, change):
    upload(world, "a.csv")
    first = save(world, "a.csv")
    folder_id = row_of(first).folder_id
    root_id = world.db.get(Folder, folder_id).parent_folder_id
    world.db.commit()
    if change == "renamed":
        FolderService.update_folder(folder_id, "kept", world.db)
    elif change == "moved":
        FolderService.move_folder(folder_id, None, world.db)
    elif change == "deleted":
        FolderService.delete_folder(folder_id, world.db)
    else:
        FolderService.update_folder(root_id, "old-output", world.db)

    again = save(world, "a.csv")

    assert again.path == f"{folder_of_agent(world)}/a.csv"
    assert row_of(again).folder_id != folder_id


def test_a_directory_left_on_disk_is_used_without_overwriting(world):
    directory = world.live.own / folder_of_agent(world)
    directory.mkdir(parents=True)
    (directory / "a.csv").write_bytes(b"left by somebody")
    upload(world, "a.csv")

    result = save(world, "a.csv")

    assert result.path == f"{folder_of_agent(world)}/a-2.csv"
    assert (directory / "a.csv").read_bytes() == b"left by somebody"


def test_a_folder_being_deleted_takes_no_file(world):
    upload(world, "a.csv")
    folder_id = row_of(save(world, "a.csv")).folder_id
    set_folder_deletions_running(world.db.get(Folder, folder_id), 1)
    world.db.commit()

    refused(world, "a.csv", SaveErrorCode.BUSY)


def test_a_folder_that_leads_outside_the_repository_is_refused(world, logs):
    upload(world, "a.csv")
    (world.live.own / "agent-output").symlink_to(world.live.other, target_is_directory=True)

    refused(world, "a.csv", SaveErrorCode.FAILED)

    assert "outside the repository" in logs.text
    assert not list(world.live.other.rglob("*.csv"))


def test_a_refused_commit_removes_only_the_new_file(world, mocker):
    upload(world, "a.csv")
    save(world, "a.csv")

    def row_for_a_missing_folder(db, resource):
        resource.folder_id = 10**9  # the foreign key is checked by the server, at the flush of the commit
        db.add(resource)
        resource.resource_id = 1

    mocker.patch.object(service.ResourceRepository, "create", side_effect=row_for_a_missing_folder)

    refused(world, "a.csv", SaveErrorCode.FAILED)


def test_a_failed_flush_removes_only_the_new_file(world, mocker):
    upload(world, "a.csv")
    save(world, "a.csv")
    mocker.patch.object(service.ResourceRepository, "create", side_effect=RuntimeError("flush failed"))

    refused(world, "a.csv", SaveErrorCode.FAILED)


# ----- types and indexing -----


@pytest.mark.parametrize("name", ["sheet.xlsx", "table.csv", "picture.png", "clip.mp4", "bundle.zip", "x.svg.gz"])
def test_other_types_are_stored_as_they_are_without_indexing(world, mocker, name):
    index = mocker.spy(silo_service.SiloService, "index_resource")
    upload(world, name, b"PK\x03\x04 raw bytes")

    result = save(world, name)

    assert result.outcome == SaveOutcome.NOT_SEARCHABLE_TYPE
    assert content_of(world, result) == b"PK\x03\x04 raw bytes"
    row = row_of(result)
    assert (row.status, row.error) == (RESOURCE_STATUS_NOT_INDEXED, None)
    assert (index.call_count, world.live.embeddings.calls, world.live.transcribe.call_count) == (0, 0, 0)
    assert sorted(os.listdir(world.live.own / folder_of_agent(world))) == [name]  # nothing was unpacked


@pytest.mark.parametrize(
    "name, shown",
    [
        ("a.exe", ".exe"), ("a.sh", ".sh"), ("a.html", ".html"), ("a.svg", ".svg"), ("a.xlsm", ".xlsm"),
        ("a.HTML", ".html"), ("a.xht", ".xht"), ("a.xhtm", ".xhtm"), ("a.csh", ".csh"), ("a.exe.", ".exe"), ("a." + "z" * 60, ".zzz"),
        ("noextension", "without an extension"), (".env", "without an extension"),
    ],
)
def test_blocked_types_are_refused_by_name(world, name, shown):
    generated(world, name)

    assert shown in refused(world, name, SaveErrorCode.BLOCKED_TYPE)


@pytest.mark.parametrize(
    "extension",
    [
        ".dotm", ".xltm", ".xlam", ".xlsb", ".potm", ".ppsm", ".ppam", ".sldm", ".xll", ".deb", ".rpm",
        ".xla", ".ppa", ".wsc", ".sct", ".ps1xml", ".inf", ".mde", ".accde", ".application", ".gadget",
        ".settingcontent-ms",
        ".msix", ".appx", ".msixbundle", ".appxbundle", ".pkg", ".so", ".elf", ".jnlp", ".chm",
    ],
)
def test_macro_files_installers_and_binaries_are_not_saved(world, extension):
    generated(world, f"file{extension}")

    refused(world, f"file{extension}", SaveErrorCode.BLOCKED_TYPE)


@pytest.mark.parametrize("extension", [".py", ".pyw", ".php", ".rb", ".pl", ".bash", ".zsh"])
def test_code_scripts_are_saved_without_indexing(world, extension):
    upload(world, f"script{extension}", b"print('this is source code, long enough to index')")

    result = save(world, f"script{extension}")

    assert result.outcome == SaveOutcome.NOT_SEARCHABLE_TYPE
    assert (result.path, row_of(result).status) == (
        f"{folder_of_agent(world)}/script{extension}", RESOURCE_STATUS_NOT_INDEXED
    )


def test_a_reserved_name_is_refused(world):
    name = f".upload-{'0' * 32}.tmp"
    generated(world, name)

    refused(world, name, SaveErrorCode.INVALID_NAME)


def test_a_failed_embedding_keeps_the_file_with_its_error(world, mocker):
    mocker.patch.object(world.live.embeddings, "embed_documents", side_effect=ConnectionError("provider down"))
    upload(world, "a.txt", WORDS)

    result = save(world, "a.txt")

    assert result.outcome == SaveOutcome.INDEXING_FAILED
    assert content_of(world, result) == WORDS
    row = row_of(result)
    assert row.status == "error" and row.error


def test_a_retired_embedding_service_gives_an_indexing_error(world, mocker):
    retired = ServiceRetiredError.__new__(ServiceRetiredError)
    retired.message = "The embedding service is retired"
    mocker.patch.object(silo_service, "_ensure_embedding_active", side_effect=retired)
    upload(world, "a.txt", WORDS)
    upload(world, "a.xlsx")

    assert save(world, "a.txt").outcome == SaveOutcome.INDEXING_FAILED
    assert save(world, "a.xlsx").outcome == SaveOutcome.NOT_SEARCHABLE_TYPE


def test_a_file_without_text_is_not_reported_as_searchable(world):
    upload(world, "empty.txt", b"")

    assert save(world, "empty.txt").outcome == SaveOutcome.INDEXING_FAILED


def test_a_file_that_grows_is_copied_up_to_its_size_when_opened(world, mocker):
    source = generated(world, "log.csv", b"first")
    place = resource_service.place_new_file

    def grow_then_place(*args, **kwargs):
        with open(source, "ab") as output:
            output.write(b" and much more")
        return place(*args, **kwargs)

    mocker.patch.object(resource_service, "place_new_file", side_effect=grow_then_place)

    assert content_of(world, save(world, "log.csv")) == b"first"


def test_a_file_replaced_after_the_checks_is_not_read(world, mocker):
    source = generated(world, "a.csv", b"checked")
    secret = generated(world, "secret.csv", b"private", conversation=OTHER_CONVERSATION)
    place = resource_service.place_new_file

    def swap_then_place(*args, **kwargs):
        source.unlink()
        source.symlink_to(secret)
        return place(*args, **kwargs)

    mocker.patch.object(resource_service, "place_new_file", side_effect=swap_then_place)

    assert content_of(world, save(world, "a.csv")) == b"checked"


# ----- replay -----


def test_a_replay_returns_the_first_result_even_without_the_source(world):
    source = generated(world, "a.csv")
    first = save(world, "a.csv", tool_call_id="call-1")
    source.unlink()

    again = save(world, "a.csv", tool_call_id="call-1")

    assert again.replayed and (again.resource_id, again.path, again.outcome) == (
        first.resource_id, first.path, first.outcome
    )
    assert rows(world.live, Resource) == {first.resource_id}
    refused(world, "a.csv", SaveErrorCode.NOT_FOUND, tool_call_id="call-2")
    set_saving(world, False)
    refused(world, "a.csv", SaveErrorCode.NOT_ENABLED, tool_call_id="call-1")


def test_a_replay_of_a_deleted_file_saves_it_again(world):
    generated(world, "a.csv")
    first = save(world, "a.csv", tool_call_id="call-1")
    assert content.delete_document(world.live, first.resource_id)

    again = save(world, "a.csv", tool_call_id="call-1")

    assert not again.replayed and again.resource_id != first.resource_id


def test_a_replay_of_a_file_moved_out_of_the_folder_saves_it_again(world):
    generated(world, "a.csv")
    first = save(world, "a.csv", tool_call_id="call-1")
    content.ResourceService.move_resource_to_folder(first.resource_id, world.live.own_id, None, world.db)

    assert save(world, "a.csv", tool_call_id="call-1").resource_id != first.resource_id


def test_the_marker_is_removed_with_the_session_files_and_kept_out_of_the_workspace(world):
    generated(world, "a.csv")
    save(world, "a.csv", tool_call_id="call-1")

    markers = list(world.tmp.rglob(".saves/*.json"))
    assert len(markers) == 1 and "conversations" not in markers[0].parts

    FileManagementService().delete_conversation_storage(world.agent_id, world.user, str(CONVERSATION))
    assert not markers[0].exists()


def test_without_a_conversation_there_is_no_replay(world):
    generated(world, "a.csv", conversation=None)

    first = save(world, "a.csv", conversation_id=None, tool_call_id="call-1")
    second = save(world, "a.csv", conversation_id=None, tool_call_id="call-1")

    assert first.resource_id != second.resource_id


def test_a_marker_does_not_hide_ephemeral_uploads(world):
    upload(world, "a.csv", memory=False)
    save(world, "a.csv", tool_call_id="call-1")

    listed = asyncio.run(FileManagementService().list_attached_files(world.agent_id, world.user, str(CONVERSATION)))

    assert [item["filename"] for item in listed] == ["a.csv"]


# ----- the limits of uploads -----


def bulkhead(mocker, slots):
    limited = bulkheads.Bulkhead("busy", slots, max_waiting=0)
    mocker.patch.object(bulkheads, "UPLOADS", limited)
    return limited


def test_a_save_takes_an_upload_slot_and_gives_it_back(world, mocker):
    limited = bulkhead(mocker, 1)
    upload(world, "a.csv")
    taken = []
    place = resource_service.place_new_file
    mocker.patch.object(
        resource_service, "place_new_file",
        side_effect=lambda *a, **k: taken.append(limited.in_use) or place(*a, **k),
    )

    save(world, "a.csv")
    refused(world, "nothing.csv", SaveErrorCode.NOT_FOUND)

    assert (taken, limited.in_use) == ([1], 0)


def test_without_a_free_slot_nothing_is_saved(world, mocker):
    bulkhead(mocker, 0)
    upload(world, "a.csv")

    assert "busy" in refused(world, "a.csv", SaveErrorCode.BUSY)


def test_a_cancelled_save_finishes_and_keeps_its_slot_until_then(world, mocker):
    limited = bulkhead(mocker, 1)
    upload(world, "a.csv")
    placing, carry_on = threading.Event(), threading.Event()
    place = resource_service.place_new_file

    def slow_place(*args, **kwargs):
        placing.set()
        assert carry_on.wait(10)
        return place(*args, **kwargs)

    mocker.patch.object(resource_service, "place_new_file", side_effect=slow_place)

    async def run():
        task = asyncio.create_task(save_file(request_for(world, "a.csv")))
        assert await asyncio.to_thread(placing.wait, 10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        held = limited.in_use
        carry_on.set()
        await asyncio.wait_for(asyncio.gather(*service._finishing), 10)
        return held

    assert asyncio.run(run()) == 1
    assert limited.in_use == 0 and not service._finishing
    assert len(rows(world.live, Resource)) == 1
    assert (world.live.own / folder_of_agent(world) / "a.csv").is_file()


# ----- the lookup before fetching -----


def test_the_name_to_fetch_for_a_name_or_the_id_of_a_generated_file(world):
    upload_id = upload(world, "mine.csv")
    generated(world, "data.csv")
    generated_id = register_outputs(world)["data.csv"]

    def lookup(reference, **overrides):
        return asyncio.run(name_to_fetch(request_for(world, reference, **overrides)))

    assert [lookup(r) for r in (generated_id, "data.csv", " output/data.csv", "later.csv")] == [
        "data.csv", "data.csv", "data.csv", "later.csv"
    ]
    assert lookup(upload_id) is None
    # Another conversation's id is only a name there, and no file has it.
    assert lookup(generated_id, conversation_id=OTHER_CONVERSATION) == generated_id
    assert lookup("data.csv", conversation_id=None, preexisting_output_files={"data.csv"}) is None
    assert lookup("data.csv", conversation_id=None, user_context={}) is None
    with pytest.raises(SaveError) as error:
        lookup("../data.csv")
    assert error.value.code == SaveErrorCode.INVALID_NAME


def test_a_generated_file_asked_by_id_takes_the_fetched_copy(world):
    generated(world, "data.csv", b"old version")
    file_id = register_outputs(world)["data.csv"]

    result = save(
        world, file_id, fetched_path=fetched_copy(world, "data.csv"), local_copies=LocalCopies.UNVERIFIED
    )

    assert (result.path, content_of(world, result)) == (f"{folder_of_agent(world)}/data.csv", b"fetched now")


@pytest.mark.parametrize("user, preexisting", [(None, {"report.csv"}), ({}, set())])
def test_a_fetched_copy_the_caller_may_not_use_does_not_hide_an_upload(world, user, preexisting):
    user = world.user if user is None else user
    file_id = upload(world, "report.csv", conversation=None, user=user, memory=False)

    result = save(
        world, "report.csv", conversation_id=None, user_context=user, turn_upload_ids=[file_id],
        working_dir=str(working_dir(world, None, user)), preexisting_output_files=preexisting,
        fetched_path=fetched_copy(world, "report.csv"), local_copies=LocalCopies.UNVERIFIED,
    )

    assert content_of(world, result) == b"uploaded"


@pytest.mark.parametrize("user, preexisting", [(None, {"report.csv"}), ({}, set())])
def test_without_a_conversation_an_upload_is_saved_by_name_beside_an_old_output(world, user, preexisting):
    user = world.user if user is None else user
    file_id = upload(world, "report.csv", conversation=None, user=user, memory=False)
    generated(world, "report.csv", conversation=None, user=user)

    result = save(
        world, "report.csv", conversation_id=None, user_context=user, turn_upload_ids=[file_id],
        working_dir=str(working_dir(world, None, user)), preexisting_output_files=preexisting,
        local_copies=LocalCopies.UNVERIFIED,
    )

    assert content_of(world, result) == b"uploaded"


def test_without_a_conversation_a_new_output_of_that_name_may_still_be_newer(world):
    file_id = upload(world, "report.csv", conversation=None, memory=False)

    refused(
        world, "report.csv", SaveErrorCode.UNVERIFIED_VERSION, conversation_id=None, turn_upload_ids=[file_id],
        local_copies=LocalCopies.UNVERIFIED,
    )


def test_only_the_records_asked_for_are_listed(world):
    first = upload(world, "a.csv")
    upload(world, "b.csv")

    _, records = FileManagementService().session_file_records(
        world.agent_id, world.user, str(CONVERSATION), only_ids=[first]
    )

    assert [(file_id, name) for file_id, name, _ in records] == [(first, "a.csv")]


def test_a_first_turn_upload_is_found_when_the_context_names_the_conversation(world):
    file_id = upload(world, "first.csv", conversation=None, memory=False)
    context = {**world.user, "conversation_id": CONVERSATION}

    result = save(world, "first.csv", user_context=context, turn_upload_ids=[file_id])

    assert content_of(world, result) == b"uploaded"


def test_without_a_conversation_only_the_records_of_this_turn_are_opened(world):
    other = upload(world, "other.csv", conversation=None, memory=False)
    mine = upload(world, "mine.csv", conversation=None, memory=False)
    next(world.tmp.rglob(f"{other}.json")).write_text("not json")
    fms_logger = logging.getLogger("services.file_management_service")
    unread = []
    handler = logging.Handler()
    handler.emit = lambda record: unread.append(record.getMessage())
    fms_logger.addHandler(handler)
    try:
        save(world, "mine.csv", conversation_id=None, turn_upload_ids=[mine])
    finally:
        fms_logger.removeHandler(handler)

    assert not [message for message in unread if "Unreadable" in message]


# ----- names and content -----


@pytest.mark.parametrize("name", ["invoice\u202efdp.csv", "a\u200b.csv", "a.csv\u200f"])
def test_invisible_format_characters_are_refused_in_a_name(world, name):
    generated(world, name)

    refused(world, name, SaveErrorCode.INVALID_NAME)


def test_a_file_that_shrinks_while_it_is_copied_is_not_saved_in_part(world, mocker):
    source = generated(world, "log.csv", b"all of the content")
    place = resource_service.place_new_file

    def shrink_then_place(*args, **kwargs):
        os.truncate(source, 3)
        return place(*args, **kwargs)

    mocker.patch.object(resource_service, "place_new_file", side_effect=shrink_then_place)

    assert "changed while it was being saved" in refused(world, "log.csv", SaveErrorCode.FAILED)
    assert not list((world.live.own / folder_of_agent(world)).iterdir())


def test_a_docx_is_saved_and_found_by_search(world):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(
            "word/document.xml",
            '<?xml version="1.0"?><w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            "<w:body><w:p><w:r><w:t>words of the contract</w:t></w:r></w:p></w:body></w:document>",
        )
    upload(world, "contract.docx", buffer.getvalue())

    result = save(world, "contract.docx")

    assert (result.outcome, row_of(result).type) == (SaveOutcome.SEARCHABLE, ".docx")
    assert search(world.live) == ["words of the contract"]


# ----- indexing that takes long or fails -----


@pytest.fixture
def blocked(world, monkeypatch):
    """Embedding calls wait until ``blocked.set()``; a save stops waiting for them after a moment."""
    monkeypatch.setattr(service, "INDEXING_WAIT_SECONDS", 0.3)
    release = threading.Event()
    embed = world.live.embeddings.embed_documents

    def wait_then_embed(texts):
        assert release.wait(20)
        return embed(texts)

    monkeypatch.setattr(world.live.embeddings, "embed_documents", wait_then_embed)
    yield release
    release.set()
    wait_for_indexing()


def wait_for_indexing():
    deadline = time.monotonic() + 20
    while bulkheads.INDEXING.in_use:
        assert time.monotonic() < deadline, "indexing did not finish"
        time.sleep(0.02)


def test_a_provider_that_does_not_answer_keeps_neither_the_turn_nor_the_slot(world, mocker, blocked):
    limited = bulkhead(mocker, 2)
    upload(world, "a.txt", WORDS)

    result = save(world, "a.txt", tool_call_id="call-1")

    assert (result.outcome, limited.in_use) == (SaveOutcome.NOT_SEARCHABLE_YET, 0)
    row = row_of(result)
    assert (row.status, row.error) == ("error", service.INDEXING_UNFINISHED_MSG)
    replay = save(world, "a.txt", tool_call_id="call-1")
    assert (replay.replayed, replay.outcome) == (True, SaveOutcome.NOT_SEARCHABLE_YET)
    with repository_lock(world.db, world.live.own_id):
        pass  # free while the file is indexed

    blocked.set()
    wait_for_indexing()

    assert (row_of(result).status, row_of(result).error) == ("indexed", None)
    assert save(world, "a.txt", tool_call_id="call-1").outcome == SaveOutcome.SEARCHABLE


def test_an_app_cannot_take_every_indexing_thread(world, blocked, monkeypatch):
    share = bulkheads.Bulkhead("busy", 10, per_app=2)
    monkeypatch.setattr(bulkheads, "INDEXING", share)
    upload(world, "a.txt", WORDS)

    first, second, third = (save(world, "a.txt", tool_call_id=f"call-{n}") for n in range(3))

    assert [first.outcome, second.outcome, third.outcome] == [
        SaveOutcome.NOT_SEARCHABLE_YET, SaveOutcome.NOT_SEARCHABLE_YET, SaveOutcome.NOT_INDEXED_BUSY
    ]
    assert (row_of(third).status, row_of(third).error) == ("error", service.INDEXING_SKIPPED_MSG)
    assert share.in_use == 2
    replay = save(world, "a.txt", tool_call_id="call-2")
    assert (replay.replayed, replay.outcome) == (True, SaveOutcome.NOT_INDEXED_BUSY)


def test_with_no_free_indexing_thread_the_save_answers_at_once(world, mocker, blocked, monkeypatch):
    pool = ThreadPoolExecutor(1)
    monkeypatch.setattr(service, "_INDEXING_POOL", pool)
    monkeypatch.setattr(service, "_INDEXING_THREADS", 1)
    limited = bulkhead(mocker, 2)
    upload(world, "a.txt", WORDS)
    first = save(world, "a.txt")  # its job keeps the only thread
    monkeypatch.setattr(service, "INDEXING_WAIT_SECONDS", 30)
    started = time.monotonic()

    second = save(world, "a.txt")

    assert time.monotonic() - started < 10
    assert (second.outcome, limited.in_use) == (SaveOutcome.NOT_SEARCHABLE_YET, 0)
    assert row_of(second).error == service.INDEXING_UNFINISHED_MSG
    blocked.set()
    wait_for_indexing()
    assert [row_of(first).status, row_of(second).status] == ["indexed", "indexed"]
    pool.shutdown()


# ----- indexing and a re-index of the same document -----


@pytest.fixture
def queued(monkeypatch):
    """The indexing jobs of saves wait for the only thread until ``queued.set()``."""
    pool, release = ThreadPoolExecutor(1), threading.Event()
    pool.submit(release.wait, 20)
    monkeypatch.setattr(service, "_INDEXING_POOL", pool)
    monkeypatch.setattr(service, "_INDEXING_THREADS", 0)
    yield release
    release.set()
    wait_for_indexing()
    pool.shutdown()


def reindex(resource_id):
    with SessionLocal() as db:
        silo_service.SiloService.reindex_resource(db.get(Resource, resource_id))


def test_a_queued_job_leaves_a_running_reindex_alone(world, queued):
    upload(world, "a.txt", WORDS)
    result = save(world, "a.txt")

    with silo_service._only_reindex_of(result.resource_id):  # a re-index is at work
        queued.set()
        wait_for_indexing()

    assert world.live.embeddings.calls == 0
    assert row_of(result).error == service.INDEXING_UNFINISHED_MSG


def test_a_queued_job_does_not_index_again_what_was_reindexed(world, queued):
    upload(world, "a.txt", WORDS)
    result = save(world, "a.txt")
    reindex(result.resource_id)

    queued.set()
    wait_for_indexing()

    assert world.live.embeddings.calls == 1
    assert search(world.live) == [WORDS.decode()]


def test_a_document_cannot_be_reindexed_while_its_job_indexes_it(world, blocked):
    upload(world, "a.txt", WORDS)
    result = save(world, "a.txt")

    with pytest.raises(ConflictError):
        reindex(result.resource_id)

    blocked.set()
    wait_for_indexing()
    assert world.live.embeddings.calls == 1
    assert (row_of(result).status, search(world.live)) == ("indexed", [WORDS.decode()])


def test_a_save_whose_document_is_being_reindexed_is_not_reported_as_failed(world, mocker):
    mocker.patch.object(silo_service.ResourceRepository, "try_lock_reindex", return_value=False)
    upload(world, "a.txt", WORDS)

    assert save(world, "a.txt").outcome == SaveOutcome.NOT_SEARCHABLE_YET
    assert world.live.embeddings.calls == 0


def test_without_a_connection_for_the_lock_the_file_stays_unindexed(world, mocker, logs):
    mocker.patch.object(
        silo_service.ResourceRepository, "try_lock_reindex", side_effect=PoolTimeoutError("QueuePool limit reached")
    )
    upload(world, "a.txt", WORDS)

    result = save(world, "a.txt")

    assert result.outcome == SaveOutcome.INDEXING_FAILED
    assert row_of(result).error == service.INDEXING_UNFINISHED_MSG
    assert f"Saved resource {result.resource_id} was not indexed (TimeoutError)" in logs.text


def test_a_pool_timeout_when_indexing_starts_leaves_a_visible_state(world, mocker):
    session = mocker.MagicMock()
    session.query.side_effect = PoolTimeoutError("QueuePool limit reached")
    mocker.patch.object(silo_service, "SessionLocal", return_value=session)
    upload(world, "a.txt", WORDS)

    result = save(world, "a.txt")

    assert result.outcome == SaveOutcome.INDEXING_FAILED
    assert (row_of(result).status, row_of(result).error) == ("error", service.INDEXING_UNFINISHED_MSG)


def test_a_file_deleted_while_it_is_indexed_is_reported(world):
    upload(world, "a.txt", WORDS)

    def delete_it():
        (resource_id,) = rows(world.live, Resource)
        assert content.delete_document(world.live, resource_id)

    world.live.embeddings.after(1, delete_it)

    with pytest.raises(SaveError) as error:
        save(world, "a.txt")

    assert (error.value.code, str(error.value)) == (SaveErrorCode.FAILED, service.DELETED_MSG)
    assert rows(world.live, Resource) == set()
    assert search(world.live) == []


# ----- a replay and a changed file -----


def test_a_replay_of_a_file_that_changed_saves_it_again(world):
    source = generated(world, "a.csv", b"first")
    first = save(world, "a.csv", tool_call_id="call-1")
    source.write_bytes(b"second")

    again = save(world, "a.csv", tool_call_id="call-1")
    third = save(world, "a.csv", tool_call_id="call-1")

    assert not again.replayed and again.resource_id != first.resource_id
    assert (content_of(world, first), content_of(world, again)) == (b"first", b"second")
    assert (third.replayed, third.resource_id) == (True, again.resource_id)


def test_a_replay_after_a_crash_does_not_save_the_older_local_copy(world):
    generated(world, "a.csv", b"v1")  # the sandbox rewrote it and did not deliver it again
    first = save(world, "a.csv", tool_call_id="call-1", fetched_path=fetched_copy(world, "a.csv", b"v2"))

    again = save(world, "a.csv", tool_call_id="call-1", local_copies=LocalCopies.LAST_DELIVERED)

    assert (again.replayed, again.resource_id) == (True, first.resource_id)
    assert rows(world.live, Resource) == {first.resource_id}


def test_a_replay_compares_the_fetched_copy(world):
    first = save(world, "a.csv", tool_call_id="call-1", fetched_path=fetched_copy(world, "a.csv", b"one"))
    same = save(world, "a.csv", tool_call_id="call-1", fetched_path=fetched_copy(world, "a.csv", b"one"))
    other = save(world, "a.csv", tool_call_id="call-1", fetched_path=fetched_copy(world, "a.csv", b"two"))

    assert (same.replayed, same.resource_id) == (True, first.resource_id)
    assert not other.replayed and content_of(world, other) == b"two"


@pytest.mark.parametrize("damage", ["", "not json", "[1]", "{}", '{"resource_id": "x", "sha256": ""}'])
def test_a_damaged_marker_is_replaced(world, damage):
    generated(world, "a.csv")
    first = save(world, "a.csv", tool_call_id="call-1")
    (marker,) = world.tmp.rglob(".saves/*.json")
    marker.write_text(damage)

    again = save(world, "a.csv", tool_call_id="call-1")

    assert not again.replayed and again.resource_id != first.resource_id
    assert hashlib.sha256(b"generated").hexdigest() in marker.read_text()


# ----- commit and folders -----


def test_a_commit_that_succeeded_but_seemed_to_fail_keeps_the_file(world, mocker):
    upload(world, "a.csv")
    commit = service.ResourceRepository.commit

    def commit_then_lose_the_answer(db):
        commit(db)
        raise OperationalError("COMMIT", {}, ConnectionError("the connection was lost"))

    mocker.patch.object(service.ResourceRepository, "commit", side_effect=commit_then_lose_the_answer)

    with pytest.raises(SaveError) as error:
        save(world, "a.csv")

    assert (error.value.code, str(error.value)) == (SaveErrorCode.FAILED, service.FAILED_MSG)
    assert (world.live.own / folder_of_agent(world) / "a.csv").read_bytes() == b"uploaded"
    assert len(rows(world.live, Resource)) == 1


def test_the_oldest_folder_of_the_agent_is_used_and_not_one_of_another_agent(world):
    root = content.add_folder(world.live, "agent-output")
    content.add_folder(world.live, f"{world.agent_id}2-Writer", root)  # agent 1 and agent 12
    content.add_folder(world.live, f"{world.agent_id}-first", root)
    content.add_folder(world.live, f"{world.agent_id}-second", root)
    upload(world, "a.csv")

    assert save(world, "a.csv").path == f"agent-output/{world.agent_id}-first/a.csv"


def test_another_app_in_the_request_saves_nothing(world):
    upload(world, "a.csv")

    refused(world, "a.csv", SaveErrorCode.NOT_ENABLED, app_id=world.live.ids.app + 1)


# ----- waiting for a slot -----


def test_only_a_few_saves_of_an_app_wait_and_a_cancelled_wait_is_given_up(world, mocker):
    limited = bulkheads.Bulkhead("busy", 0, max_waiting=32)
    mocker.patch.object(bulkheads, "UPLOADS", limited)
    mocker.patch.object(bulkheads, "WAIT_SECONDS", 20)
    upload(world, "a.csv")
    app_id = world.live.ids.app

    async def run():
        tasks = [
            asyncio.create_task(save_file(request_for(world, "a.csv")))
            for _ in range(service.MAX_WAITING_SAVES_PER_APP)
        ]
        async with asyncio.timeout(10):
            while limited.queued(app_id) < service.MAX_WAITING_SAVES_PER_APP:
                await asyncio.sleep(0.02)
        started = time.monotonic()
        with pytest.raises(SaveError) as error:
            await save_file(request_for(world, "a.csv"))
        refused_at_once = error.value.code == SaveErrorCode.BUSY and time.monotonic() - started < 5
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        async with asyncio.timeout(10):
            while limited.waiting:
                await asyncio.sleep(0.02)
        return refused_at_once

    assert asyncio.run(run())
    assert (limited.waiting, limited.queued(app_id), limited.in_use) == (0, 0, 0)
    assert rows(world.live, Resource) == set()
