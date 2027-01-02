"""Saving the silos of an agent through the internal and public APIs (FR-6, FR-9, FR-10, FR-14, FR-24)."""

import logging

import pytest
from sqlalchemy import event, func, select

from models.agent import Agent
from models.app_collaborator import AppCollaborator, CollaborationRole
from models.ocr_agent import OCRAgent
from models.output_parser import OutputParser
from models.repository import PLAYGROUND_MEDIA_REPO_TYPE, Repository
from schemas.import_schemas import ConflictMode
from services.agent_export_service import AgentExportService
from services.agent_import_service import AgentImportService
from tests.factories import AppFactory, SiloFactory

REGION = [{"field": "region", "op": "$eq", "value": "north"}]
USE_SILO_IDS = "silo_id is no longer accepted: use silo_ids"
OCR_NO_SILOS = "OCR agents have no silos"


def _silo(db, app, name, fields=None, repository=None):
    """A silo of ``app``; ``fields`` declares its metadata, ``repository`` is the type of the one it belongs to."""
    silo = SiloFactory(app=app, name=name)
    db.flush()
    if fields is not None:
        parser = OutputParser(name=f"{name} metadata", app_id=app.app_id,
                              fields=[{"name": n, "type": t} for n, t in fields])
        db.add(parser)
        db.flush()
        silo.metadata_definition_id = parser.parser_id
    if repository:
        db.add(Repository(name=f"{name} repository", app_id=app.app_id, silo_id=silo.silo_id, type=repository))
    db.flush()
    return silo


@pytest.fixture
def silos(factories, fake_app):
    """``a`` and ``b`` belong to repositories and declare ``region``; only ``a`` declares ``year``. ``plain``
    has neither a repository nor metadata. ``foreign`` is of another App and ``temp`` is a conversation silo."""
    db = factories
    other = AppFactory()
    ids = {
        "a": _silo(db, fake_app, "A", [("region", "str"), ("year", "int")], "default").silo_id,
        "b": _silo(db, fake_app, "B", [("region", "str")], "default").silo_id,
        "plain": _silo(db, fake_app, "plain").silo_id,
        "foreign": _silo(db, other, "foreign").silo_id,
        "temp": _silo(db, fake_app, "temp", repository=PLAYGROUND_MEDIA_REPO_TYPE).silo_id,
        "missing": 999_999,
    }
    db.commit()
    return ids


@pytest.fixture
def editor(app_editor_headers, db):
    db.commit()
    return app_editor_headers


@pytest.fixture
def api_key(fake_api_key, db):
    db.commit()
    return {"X-API-KEY": fake_api_key.key}


def _attached(db, agent_id):
    """What is stored: [(silo_id, can_get_files)] in order."""
    db.expire_all()
    agent = db.get(Agent, agent_id)
    return [(a.silo_id, a.can_get_files) for a in agent.silo_associations]


def _saving(db, agent_id):
    """What is stored: {silo_id: (can_get_files, can_save_files)}."""
    db.expire_all()
    return {a.silo_id: (a.can_get_files, a.can_save_files) for a in db.get(Agent, agent_id).silo_associations}


def _agent_count(db, app_id):
    db.expire_all()
    return db.scalar(select(func.count()).select_from(Agent).where(Agent.app_id == app_id))


# ==================== INTERNAL API ====================


@pytest.fixture
def internal(client, fake_app, editor):
    class Api:
        base = f"/internal/apps/{fake_app.app_id}/agents"

        def post(self, agent_id=0, headers=None, **body):
            return client.post(f"{self.base}/{agent_id}", headers=headers or editor,
                               json={"name": "agent", "type": "agent", **body})

        def saved(self, agent_id=0, **body):
            response = self.post(agent_id, **body)
            assert response.status_code == 200, response.text
            return response.json()

        def get(self, path, headers=None, **params):
            return client.get(f"{self.base}/{path}", headers=headers or editor, params=params)

    return Api()


def test_the_requested_order_is_kept_and_read_back(internal, db, silos):
    order = [silos["plain"], silos["a"], silos["b"]]
    detail = internal.saved(silo_ids=order)
    agent_id = detail["agent_id"]

    assert detail["silo_ids"] == order and "silo_id" not in detail
    assert [(s["silo_id"], s["has_repository"], s["can_get_files"]) for s in detail["attached_silos"]] == [
        (silos["plain"], False, True), (silos["a"], True, True), (silos["b"], True, True),
    ]
    assert [s["name"] for s in detail["attached_silos"]] == ["plain", "A", "B"]
    assert detail["attached_silos"][0]["metadata_definition"] is None
    assert [f["name"] for f in detail["attached_silos"][1]["metadata_definition"]["fields"]] == ["region", "year"]
    available = {s["silo_id"]: s["has_repository"] for s in detail["silos"]}
    assert available == {silos["a"]: True, silos["b"]: True, silos["plain"]: False}

    assert internal.saved(agent_id, silo_ids=order[::-1])["silo_ids"] == order[::-1]
    assert internal.get(agent_id).json()["silo_ids"] == order[::-1]
    assert _attached(db, agent_id) == [(i, True) for i in order[::-1]]


def test_omitted_keeps_the_silos_and_empty_detaches_them(internal, db, silos):
    agent_id = internal.saved(silo_ids=[silos["a"], silos["b"]])["agent_id"]

    assert internal.saved(agent_id, name="renamed")["silo_ids"] == [silos["a"], silos["b"]]
    assert internal.saved(agent_id, silo_ids=[])["silo_ids"] == []
    assert _attached(db, agent_id) == []


@pytest.mark.parametrize("body", [
    {"silo_ids": None},
    {"silo_ids": ["a", "a"]},
    {"silo_settings": None},
    {"silo_settings": [{"silo_id": "a", "can_get_files": True}, {"silo_id": "a", "can_get_files": False}]},
    {"silo_settings": [{"silo_id": "a", "can_get_files": None}]},
    {"silo_settings": [{"silo_id": "a", "can_save_files": None}]},
    {"silo_settings": [{"silo_id": "a", "can_get_files": True, "can_save_files": None}]},
])
def test_null_and_repeated_ids_are_rejected(internal, db, fake_app, silos, body):
    def resolve(value):
        if isinstance(value, list):
            return [resolve(item) for item in value]
        if isinstance(value, dict):
            return {k: silos.get(v, v) if k == "silo_id" else v for k, v in value.items()}
        return silos.get(value, value)

    before = _agent_count(db, fake_app.app_id)

    response = internal.post(**{key: resolve(value) for key, value in body.items()})

    assert response.status_code == 422, response.text
    assert _agent_count(db, fake_app.app_id) == before


@pytest.mark.parametrize("extra", [{}, {"silo_ids": []}])
@pytest.mark.parametrize("value", [None, "a"])
@pytest.mark.parametrize("agent_type, message", [("agent", USE_SILO_IDS), ("ocr_agent", OCR_NO_SILOS)])
def test_silo_id_is_rejected_whatever_its_value(internal, db, fake_app, silos, extra, value, agent_type, message):
    agent_id = internal.saved(silo_ids=[silos["b"]])["agent_id"]
    before = _agent_count(db, fake_app.app_id)

    for target in (0, agent_id):
        response = internal.post(target, type=agent_type, silo_id=silos.get(value, value), **extra)
        assert response.status_code == 422 and message in response.text, response.text

    assert _agent_count(db, fake_app.app_id) == before
    assert _attached(db, agent_id) == [(silos["b"], True)]


def test_an_ocr_agent_takes_no_silos(internal, db, fake_app, silos):
    before = _agent_count(db, fake_app.app_id)

    response = internal.post(type="ocr_agent", silo_ids=[silos["a"]])

    assert response.status_code == 400 and response.json()["detail"] == OCR_NO_SILOS
    assert _agent_count(db, fake_app.app_id) == before
    assert internal.saved(type="ocr_agent", silo_ids=[])["silo_ids"] == []


@pytest.mark.parametrize("which", ["foreign", "temp", "missing"])
def test_a_silo_outside_the_app_is_like_a_missing_one(internal, db, fake_app, silos, which):
    agent_id = internal.saved(silo_ids=[silos["a"]])["agent_id"]
    before = _agent_count(db, fake_app.app_id)

    for target in (0, agent_id):
        response = internal.post(target, silo_ids=[silos["b"], silos[which]])
        assert response.status_code == 400
        assert response.json()["detail"] == (
            f"silo_ids: silo {silos[which]} does not exist or does not belong to this app"
        )

    assert _agent_count(db, fake_app.app_id) == before
    assert _attached(db, agent_id) == [(silos["a"], True)]


def test_a_viewer_reads_the_silos_but_cannot_change_them(internal, db, silos, app_viewer_headers):
    agent_id = internal.saved(silo_ids=[silos["a"]])["agent_id"]
    db.commit()

    for body in ({"silo_ids": []}, {"silo_settings": [{"silo_id": silos["a"], "can_get_files": False}]}):
        assert internal.post(agent_id, headers=app_viewer_headers, **body).status_code == 403

    assert internal.get(agent_id, headers=app_viewer_headers).json()["silo_ids"] == [silos["a"]]
    assert _attached(db, agent_id) == [(silos["a"], True)]


def test_the_read_setting_survives_until_the_silo_is_detached(internal, db, silos):
    a, b = silos["a"], silos["b"]
    detail = internal.saved(silo_ids=[a, b], silo_settings=[{"silo_id": a, "can_get_files": False}])
    agent_id = detail["agent_id"]
    assert [s["can_get_files"] for s in detail["attached_silos"]] == [False, True]

    internal.saved(agent_id, name="renamed")
    assert _attached(db, agent_id) == [(a, False), (b, True)]
    internal.saved(agent_id, silo_ids=[b, a])
    assert _attached(db, agent_id) == [(b, True), (a, False)]
    internal.saved(agent_id, silo_settings=[{"silo_id": b, "can_get_files": False}])
    assert _attached(db, agent_id) == [(b, False), (a, False)]  # only the listed silo changes

    internal.saved(agent_id, silo_ids=[b])
    internal.saved(agent_id, silo_ids=[b, a])
    assert _attached(db, agent_id) == [(b, False), (a, True)]


@pytest.mark.parametrize("which, reason", [("b", "is not attached to this agent"), ("plain", "has no repository")])
def test_a_setting_for_a_silo_that_cannot_have_it_is_rejected(internal, db, fake_app, silos, which, reason):
    agent_id = internal.saved(silo_ids=[silos["a"], silos["plain"]])["agent_id"]
    before = _agent_count(db, fake_app.app_id)
    body = {"silo_ids": [silos["a"], silos["plain"]],
            "silo_settings": [{"silo_id": silos["a"], "can_get_files": False},
                              {"silo_id": silos[which], "can_get_files": False}]}

    for target in (0, agent_id):
        response = internal.post(target, **body)
        assert response.status_code == 400
        assert response.json()["detail"] == f"silo_settings: silo {silos[which]} {reason}"

    assert _agent_count(db, fake_app.app_id) == before
    assert _attached(db, agent_id) == [(silos["a"], True), (silos["plain"], True)]


@pytest.mark.parametrize("clause, reason", [
    ({"field": "year", "op": "$gte", "value": 2020}, "silo 'B' does not declare the field 'year'"),
    ({"field": "region", "op": "$in", "value": "north"}, "silo 'A' cannot use the value given for the field 'region'"),
])
def test_every_silo_must_be_able_to_apply_the_fixed_filters(internal, db, fake_app, silos, clause, reason):
    before = _agent_count(db, fake_app.app_id)

    response = internal.post(silo_ids=[silos["a"], silos["b"]], rag_fixed_filters=[clause])

    assert response.status_code == 400 and response.json()["detail"] == f"rag_fixed_filters: {reason}"
    assert _agent_count(db, fake_app.app_id) == before


def test_a_value_is_converted_per_silo_and_system_fields_count(internal, silos):
    internal.saved(silo_ids=[silos["a"]], rag_fixed_filters=[{"field": "year", "op": "$eq", "value": "2020"}])
    internal.saved(silo_ids=[silos["a"], silos["plain"]],
                   rag_fixed_filters=[{"field": "page", "op": "$gte", "value": 1}])

    response = internal.post(silo_ids=[silos["a"]],
                             rag_fixed_filters=[{"field": "year", "op": "$eq", "value": "secret"}])

    assert response.status_code == 400 and "secret" not in response.text


def test_attaching_a_silo_checks_the_stored_filters(internal, db, silos):
    a, b, plain = silos["a"], silos["b"], silos["plain"]
    agent_id = internal.saved(silo_ids=[a], rag_fixed_filters=REGION)["agent_id"]

    response = internal.post(agent_id, silo_ids=[a, plain])  # the filters are not mentioned

    assert response.status_code == 400
    assert response.json()["detail"] == "rag_fixed_filters: silo 'plain' does not declare the field 'region'"
    assert _attached(db, agent_id) == [(a, True)]
    assert internal.saved(agent_id, silo_ids=[a, b])["rag_fixed_filters"] == REGION


def test_an_invalid_stored_filter_does_not_block_other_edits(internal, db, silos):
    a, b = silos["a"], silos["b"]
    agent_id = internal.saved(silo_ids=[a, b], rag_fixed_filters=REGION)["agent_id"]
    db.get(Agent, agent_id).rag_fixed_filters = [{"field": "gone", "op": "$eq", "value": "x"}]
    db.commit()
    stored = [{"field": "gone", "op": "$eq", "value": "x"}]

    assert internal.saved(agent_id, name="renamed")["rag_fixed_filters"] == stored
    # The form sends everything back: nothing changes, so nothing is checked.
    internal.saved(agent_id, silo_ids=[b, a], rag_fixed_filters=stored)
    assert internal.post(agent_id, silo_ids=[a]).status_code == 400


def test_without_silos_filters_are_kept_but_new_ones_are_rejected(internal, silos):
    agent_id = internal.saved(silo_ids=[silos["a"]], rag_fixed_filters=REGION)["agent_id"]

    assert internal.saved(agent_id, silo_ids=[], rag_fixed_filters=REGION)["rag_fixed_filters"] == REGION
    assert internal.saved(agent_id, name="renamed")["rag_fixed_filters"] == REGION
    assert internal.post(agent_id, rag_fixed_filters=[]).status_code == 409  # a tab with the old form
    response = internal.post(agent_id, silo_ids=[], rag_fixed_filters=[{"field": "page", "op": "$eq", "value": 1}])
    assert response.status_code == 400 and "has a silo" in response.json()["detail"]
    assert internal.saved(agent_id, silo_ids=[], rag_fixed_filters=[])["rag_fixed_filters"] == []


def test_a_tab_with_the_old_form_cannot_clear_the_fixed_filters(internal, db, silos):
    """That form reads ``silo_id``, finds none and sends an empty filter list without any silo field."""
    agent_id = internal.saved(silo_ids=[silos["a"]], rag_fixed_filters=REGION)["agent_id"]

    response = internal.post(agent_id, name="renamed", rag_fixed_filters=[])
    assert response.status_code == 409 and "Reload the page" in response.json()["detail"]
    db.expire_all()
    agent = db.get(Agent, agent_id)
    assert (agent.name, agent.rag_fixed_filters) == ("agent", REGION)

    assert internal.saved(agent_id, silo_ids=[silos["a"]], rag_fixed_filters=[])["rag_fixed_filters"] == []
    internal.saved(agent_id, name="renamed", rag_fixed_filters=[])  # nothing to lose


def test_two_values_for_the_same_filter_are_rejected(internal, silos):
    clauses = [{"field": "region", "op": "$ne", "value": value} for value in ("north", "south")]
    response = internal.post(silo_ids=[silos["a"]], rag_fixed_filters=clauses)
    assert response.status_code == 400
    assert response.json()["detail"] == "rag_fixed_filters: the field 'region' has two different values for '$ne'"

    infinite = {"field": "year", "op": "$eq", "value": "1e999"}
    assert internal.post(silo_ids=[silos["a"]], rag_fixed_filters=[infinite]).status_code == 400


@pytest.mark.parametrize("field", ["silo_ids", "silo_settings"])
def test_the_number_of_silos_is_limited(internal, field):
    items = list(range(1, 102))
    if field == "silo_settings":
        items = [{"silo_id": i, "can_get_files": True} for i in items]
    response = internal.post(**{field: items})
    assert response.status_code == 422 and "at most 100" in response.text


def test_the_public_api_limits_the_list_before_reading_it(client):
    """The body is validated before the API key: a huge list must cost nothing."""
    response = client.post("/public/v1/app/1/agents/", headers={"X-API-KEY": "none"},
                           json={"name": "x", "silo_ids": list(range(20_000))})
    assert response.status_code == 422 and "at most 100" in response.text


def test_chat_filter_fields_are_the_union_of_all_silos(internal, silos):
    tool_id = internal.saved(silo_ids=[silos["plain"], silos["a"]], is_tool=True)["agent_id"]

    response = internal.get("0/available-chat-filter-fields", silo_ids=[silos["b"]])
    assert [f["name"] for f in response.json()["fields"]] == ["region"]
    response = internal.get("0/available-chat-filter-fields", tool_ids=[tool_id])
    assert [f["name"] for f in response.json()["fields"]] == ["region", "year"]

    detail = internal.saved(silo_ids=[silos["plain"], silos["b"]], exposed_chat_filters=["region"])
    assert detail["exposed_chat_filters"] == ["region"]


def test_an_update_locks_the_agent_row(internal, db, silos):
    agent_id = internal.saved()["agent_id"]
    statements = []
    connection = db.connection()

    def listener(conn, cursor, statement, *args):
        statements.append(statement)

    event.listen(connection, "before_cursor_execute", listener)
    try:
        internal.saved(agent_id, silo_ids=[silos["a"]])
    finally:
        event.remove(connection, "before_cursor_execute", listener)

    lock = next(i for i, s in enumerate(statements) if "FOR NO KEY UPDATE" in s)
    assert not any("agent_silos" in s for s in statements[:lock] if s.startswith(("INSERT", "UPDATE", "DELETE")))


# ==================== "SAVE FILES" (FR-14) ====================


def _save_setting(silo_id, value=True):
    return {"silo_id": silo_id, "can_save_files": value}


def test_saving_is_off_until_an_editor_turns_it_on_and_a_viewer_only_reads_it(
    internal, db, silos, app_viewer_headers
):
    a, b = silos["a"], silos["b"]
    detail = internal.saved(silo_ids=[a, b])
    agent_id = detail["agent_id"]
    assert [s["can_save_files"] for s in detail["attached_silos"]] == [False, False]
    assert _saving(db, agent_id) == {a: (True, False), b: (True, False)}

    detail = internal.saved(agent_id, silo_settings=[_save_setting(b)])
    assert [s["can_save_files"] for s in detail["attached_silos"]] == [False, True]

    for value in (True, False):
        response = internal.post(agent_id, headers=app_viewer_headers, silo_settings=[_save_setting(a, value)])
        assert response.status_code == 403
    read = internal.get(agent_id, headers=app_viewer_headers).json()["attached_silos"]
    assert [s["can_save_files"] for s in read] == [False, True]
    assert _saving(db, agent_id) == {a: (True, False), b: (True, True)}

    assert internal.saved(agent_id, silo_settings=[_save_setting(b, False)])
    assert _saving(db, agent_id)[b] == (True, False)


def test_a_new_agent_can_be_created_with_saving_on(internal, db, silos):
    detail = internal.saved(silo_ids=[silos["a"]], silo_settings=[_save_setting(silos["a"])])

    assert _saving(db, detail["agent_id"]) == {silos["a"]: (True, True)}


def test_each_setting_changes_only_when_it_is_sent(internal, db, silos):
    a = silos["a"]
    agent_id = internal.saved(silo_ids=[a])["agent_id"]

    internal.saved(agent_id, silo_settings=[{"silo_id": a, "can_get_files": False}])
    assert _saving(db, agent_id)[a] == (False, False)
    internal.saved(agent_id, silo_settings=[_save_setting(a)])
    assert _saving(db, agent_id)[a] == (False, True)
    internal.saved(agent_id, silo_settings=[{"silo_id": a, "can_get_files": True}])
    assert _saving(db, agent_id)[a] == (True, True)
    internal.saved(agent_id, silo_settings=[{"silo_id": a}])
    assert _saving(db, agent_id)[a] == (True, True)
    internal.saved(agent_id, silo_settings=[{"silo_id": a, "can_get_files": False, "can_save_files": False}])
    assert _saving(db, agent_id)[a] == (False, False)


def test_saving_stays_on_until_the_silo_is_detached(internal, db, silos):
    a, b = silos["a"], silos["b"]
    agent_id = internal.saved(silo_ids=[a, b], silo_settings=[_save_setting(a)])["agent_id"]

    internal.saved(agent_id, name="renamed")
    internal.saved(agent_id, silo_ids=[b, a])
    assert _saving(db, agent_id) == {b: (True, False), a: (True, True)}

    internal.saved(agent_id, silo_ids=[b])
    internal.saved(agent_id, silo_ids=[b, a])
    assert _saving(db, agent_id) == {b: (True, False), a: (True, False)}


@pytest.mark.parametrize("which, value, reason", [
    ("b", True, "is not attached to this agent"),
    ("b", False, "is not attached to this agent"),
    ("plain", True, "has no repository"),
])
def test_saving_cannot_be_set_on_a_silo_that_cannot_have_it(internal, db, fake_app, silos, which, value, reason):
    agent_id = internal.saved(silo_ids=[silos["a"], silos["plain"]])["agent_id"]
    before = _agent_count(db, fake_app.app_id)
    body = {"silo_ids": [silos["a"], silos["plain"]],
            "silo_settings": [_save_setting(silos["a"]), _save_setting(silos[which], value)]}

    for target in (0, agent_id):
        response = internal.post(target, **body)
        assert response.status_code == 400
        assert response.json()["detail"] == f"silo_settings: silo {silos[which]} {reason}"

    assert _agent_count(db, fake_app.app_id) == before
    assert _saving(db, agent_id) == {silos["a"]: (True, False), silos["plain"]: (True, False)}


def test_saving_can_always_be_turned_off_on_a_silo_without_a_repository(internal, db, silos):
    plain = silos["plain"]
    agent_id = internal.saved(silo_ids=[plain], silo_settings=[_save_setting(plain, False)])["agent_id"]
    # As if its repository had gone while the setting was on.
    db.get(Agent, agent_id).silo_associations[0].can_save_files = True
    db.commit()

    for body in ([{"silo_id": plain, "can_get_files": False, "can_save_files": False}], [{"silo_id": plain}]):
        response = internal.post(agent_id, silo_settings=body)
        assert response.status_code == 400 and "has no repository" in response.json()["detail"]
    internal.saved(agent_id, silo_settings=[_save_setting(plain, False)])

    assert _saving(db, agent_id) == {plain: (True, False)}


@pytest.mark.parametrize("which", ["foreign", "temp"])
def test_a_stored_silo_outside_the_app_takes_no_setting(internal, db, silos, which):
    """Without silo_ids the stored attachments count, and only those of silos the App can see."""
    a, other = silos["a"], silos[which]
    agent_id = internal.saved(silo_ids=[a])["agent_id"]
    db.get(Agent, agent_id).set_silo_ids([a, other])
    db.commit()

    for setting in (_save_setting(other), _save_setting(other, False), {"silo_id": other, "can_get_files": False}):
        response = internal.post(agent_id, silo_settings=[setting])
        assert response.status_code == 400
        assert response.json()["detail"] == f"silo_settings: silo {other} is not attached to this agent"

    assert _saving(db, agent_id) == {a: (True, False), other: (True, False)}


@pytest.fixture
def save_log(caplog):
    """The lines about "save files" (the project logger does not propagate to the root one)."""
    from services import agent_service

    agent_service.logger.addHandler(caplog.handler)
    caplog.set_level(logging.INFO)
    yield lambda: [
        (r.levelno, r.getMessage()) for r in caplog.records if "can_save_files changed" in r.getMessage()
    ]
    agent_service.logger.removeHandler(caplog.handler)


def test_every_change_of_saving_is_logged_with_ids_only(internal, public, db, fake_app, silos, save_log):
    a, b = silos["a"], silos["b"]
    user = db.scalar(select(AppCollaborator.user_id).where(
        AppCollaborator.app_id == fake_app.app_id, AppCollaborator.role == CollaborationRole.EDITOR
    ))

    def line(silo_id, value, user_id=user):
        message = (
            f"Agent silo can_save_files changed: user_id={user_id} agent_id={agent_id} "
            f"silo_id={silo_id} can_save_files={value}"
        )
        return logging.INFO, message

    agent_id = internal.saved(silo_ids=[a, b], silo_settings=[_save_setting(a)])["agent_id"]
    assert save_log() == [line(a, True)]

    internal.saved(agent_id, name="renamed", silo_settings=[_save_setting(a), _save_setting(b, False)])
    assert save_log() == [line(a, True)]  # nothing changed

    internal.saved(agent_id, silo_settings=[_save_setting(a, False), _save_setting(b)])
    assert save_log()[1:] == sorted([line(a, False), line(b, True)], key=lambda entry: entry[1])

    _ok(public.update(agent_id, silo_ids=[a]))  # detaching takes the access away too
    assert save_log()[3:] == [line(b, False, user_id=None)]


def test_saving_cannot_be_set_on_a_silo_detached_by_the_same_request(internal, db, silos):
    a, b = silos["a"], silos["b"]
    agent_id = internal.saved(silo_ids=[a, b])["agent_id"]

    response = internal.post(agent_id, silo_ids=[a], silo_settings=[_save_setting(b)])

    assert response.status_code == 400 and "is not attached" in response.json()["detail"]
    assert _saving(db, agent_id) == {a: (True, False), b: (True, False)}


# ==================== PUBLIC API ====================


@pytest.fixture
def public(client, fake_app, api_key):
    class Api:
        base = f"/public/v1/app/{fake_app.app_id}/agents"

        def create(self, suffix="/", **body):
            return client.post(f"{self.base}{suffix}", headers=api_key, json={"name": "agent", **body})

        def update(self, agent_id, prefix="", **body):
            return client.put(f"{self.base}/{prefix}{agent_id}", headers=api_key, json={"name": "agent", **body})

        def get(self, path):
            return client.get(f"{self.base}/{path}", headers=api_key)

    return Api()


def _ok(response):
    assert response.status_code in (200, 201), response.text
    agent = response.json()["agent"]
    assert "silo_id" not in agent and "silo_settings" not in agent and "attached_silos" not in agent
    return agent


def test_public_silo_ids_sets_the_list_in_order(public, db, silos):
    order = [silos["b"], silos["plain"], silos["a"]]
    agent_id = _ok(public.create(silo_ids=order))["agent_id"]

    assert _ok(public.get(agent_id))["silo_ids"] == order
    listed = {a["agent_id"]: a for a in public.get("").json()["agents"]}
    assert listed[agent_id]["silo_ids"] == order and "silo_id" not in listed[agent_id]
    assert _ok(public.update(agent_id, silo_ids=order[::-1]))["silo_ids"] == order[::-1]
    assert _ok(public.update(agent_id))["silo_ids"] == order[::-1]
    assert [silo_id for silo_id, _ in _attached(db, agent_id)] == order[::-1]
    assert _ok(public.update(agent_id, silo_ids=[]))["silo_ids"] == []
    assert _attached(db, agent_id) == []
    assert _ok(public.create())["silo_ids"] == []


@pytest.mark.parametrize("body, message", [
    ({"silo_ids": None}, "silo_ids"),
    ({"silo_ids": [1, 1]}, "repeated silo ids"),
    ({"silo_id": None}, USE_SILO_IDS),
    ({"silo_id": 1}, USE_SILO_IDS),
    ({"silo_id": 1, "silo_ids": []}, USE_SILO_IDS),
])
def test_public_rejects_bad_silo_bodies(public, db, fake_app, silos, body, message):
    agent_id = _ok(public.create(silo_ids=[silos["a"]]))["agent_id"]
    before = _agent_count(db, fake_app.app_id)

    for response in (public.create(**body), public.update(agent_id, **body)):
        assert response.status_code == 422 and message in response.text, response.text

    assert _agent_count(db, fake_app.app_id) == before
    assert _attached(db, agent_id) == [(silos["a"], True)]


def test_public_ocr_endpoints_have_no_silos(public, db, fake_app, silos):
    agent_id = _ok(public.create("/ocr"))["agent_id"]
    assert isinstance(db.get(Agent, agent_id), OCRAgent)
    before = _agent_count(db, fake_app.app_id)

    for body in ({"silo_id": None}, {"silo_id": silos["a"]}):
        for response in (public.create("/ocr", **body), public.update(agent_id, "ocr/", **body)):
            assert response.status_code == 422 and OCR_NO_SILOS in response.text, response.text
    for response in (
        public.create("/ocr", silo_ids=[silos["a"]]),
        public.update(agent_id, "ocr/", silo_ids=[silos["a"]]),
        public.update(agent_id, silo_ids=[silos["a"]]),
    ):
        assert response.status_code == 400 and response.json()["detail"] == OCR_NO_SILOS, response.text

    assert _agent_count(db, fake_app.app_id) == before
    assert _ok(public.update(agent_id, "ocr/", silo_ids=[]))["silo_ids"] == []


@pytest.mark.parametrize("which", ["foreign", "temp", "missing"])
def test_public_silo_outside_the_app_is_like_a_missing_one(public, db, fake_app, silos, which):
    agent_id = _ok(public.create(silo_ids=[silos["a"]]))["agent_id"]
    before = _agent_count(db, fake_app.app_id)

    for response in (public.create(silo_ids=[silos[which]]), public.update(agent_id, silo_ids=[silos[which]])):
        assert response.status_code == 400
        assert response.json()["detail"] == (
            f"silo_ids: silo {silos[which]} does not exist or does not belong to this app"
        )

    assert _agent_count(db, fake_app.app_id) == before
    assert _attached(db, agent_id) == [(silos["a"], True)]


def test_public_returns_the_reason_a_filter_was_rejected(public, db, fake_app, silos):
    agent_id = _ok(public.create(silo_ids=[silos["a"]], rag_fixed_filters=REGION))["agent_id"]
    before = _agent_count(db, fake_app.app_id)
    reason = "rag_fixed_filters: silo 'plain' does not declare the field 'region'"

    for response in (
        public.create(silo_ids=[silos["plain"]], rag_fixed_filters=REGION),
        public.update(agent_id, silo_ids=[silos["a"], silos["plain"]]),
    ):
        assert response.status_code == 400 and response.json()["detail"] == reason

    assert _agent_count(db, fake_app.app_id) == before
    assert _attached(db, agent_id) == [(silos["a"], True)]


def test_public_neither_shows_nor_changes_the_read_setting(public, db, silos):
    a, b = silos["a"], silos["b"]
    agent_id = _ok(public.create(silo_ids=[a]))["agent_id"]
    db.get(Agent, agent_id).silo_associations[0].can_get_files = False
    db.commit()

    _ok(public.update(agent_id, silo_ids=[b, a], silo_settings=[{"silo_id": a, "can_get_files": True}]))

    assert _attached(db, agent_id) == [(b, True), (a, False)]
    _ok(public.update(agent_id, name="renamed"))
    assert _attached(db, agent_id) == [(b, True), (a, False)]


@pytest.mark.parametrize("stored, sent", [(False, True), (True, False)])
def test_public_neither_shows_nor_changes_saving(public, db, silos, stored, sent):
    a, b = silos["a"], silos["b"]
    agent_id = _ok(public.create(silo_ids=[a]))["agent_id"]
    db.get(Agent, agent_id).silo_associations[0].can_save_files = stored
    db.commit()
    extra = {"silo_settings": [_save_setting(a, sent)], "can_save_files": sent}

    response = public.update(agent_id, silo_ids=[b, a], **extra)
    _ok(response)
    assert "can_save_files" not in response.text
    assert _saving(db, agent_id) == {b: (True, False), a: (True, stored)}
    _ok(public.update(agent_id, name="renamed", **extra))
    assert _saving(db, agent_id)[a] == (True, stored)
    assert "can_save_files" not in public.get(agent_id).text + public.get("").text


def test_public_create_cannot_turn_saving_on(public, db, silos):
    a = silos["a"]

    agent_id = _ok(public.create(silo_ids=[a], silo_settings=[_save_setting(a)], can_save_files=True))["agent_id"]

    assert _saving(db, agent_id) == {a: (True, False)}


# ==================== IMPORT ====================


def test_an_import_attaches_the_silos_in_order(db, fake_app, fake_ai_service, fake_user, silos):
    a, b, plain = silos["a"], silos["b"], silos["plain"]
    agent = Agent(name="exported", app_id=fake_app.app_id, service_id=fake_ai_service.service_id, has_memory=False)
    agent.set_silo_ids([plain, a])
    agent.silo_associations[1].can_get_files = False
    db.add(agent)
    db.commit()
    export = AgentExportService(db).export_agent(
        agent.agent_id, fake_app.app_id, fake_user.user_id, include_ai_service=False, include_silo=False,
    )

    def run(mode, silo_id):
        summary = AgentImportService(db).import_agent(
            export, fake_app.app_id, mode, selected_ai_service_id=fake_ai_service.service_id,
            selected_silo_id=silo_id,
        )
        db.commit()
        return summary.component_id

    assert _attached(db, run(ConflictMode.RENAME, b)) == [(b, True), (a, False)]
    # An override replaces the silos; both entries resolve to a, attached once with the stricter setting.
    assert run(ConflictMode.OVERRIDE, a) == agent.agent_id
    assert _attached(db, agent.agent_id) == [(a, False)]


def test_a_boolean_filter_is_saved_as_true_or_false_and_an_older_spelling_does_not_block_edits(internal, db, fake_app):
    silo_id = _silo(db, fake_app, "flags", [("public", "bool")], "default").silo_id
    db.commit()
    spelled = [{"field": "public", "op": "$eq", "value": "yes"}]

    response = internal.post(silo_ids=[silo_id], rag_fixed_filters=spelled)
    assert response.status_code == 400 and response.json()["detail"] == (
        "rag_fixed_filters: silo 'flags' needs true or false for the field 'public'"
    )

    agent_id = internal.saved(silo_ids=[silo_id], rag_fixed_filters=[{**spelled[0], "value": "true"}])["agent_id"]
    db.get(Agent, agent_id).rag_fixed_filters = spelled  # saved before this rule
    db.commit()
    assert internal.saved(agent_id, name="renamed")["rag_fixed_filters"] == spelled
