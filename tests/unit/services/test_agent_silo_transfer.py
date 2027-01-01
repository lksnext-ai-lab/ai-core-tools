"""The list of silos an agent export file carries, whichever version wrote it (FR-12, AD-13)."""

from unittest.mock import MagicMock

import pytest
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError

from schemas.export_schemas import (
    AgentExportFileSchema,
    ExportAgentSchema,
    ExportAgentSiloSchema,
    ExportMetadataSchema,
    ExportSiloSchema,
)
from services.agent_silo_transfer import (
    agent_silo_names,
    attach_silos,
    keep_fixed_filters_applicable,
    safe_reason,
    silo_entries,
    silo_list_warnings,
)
from utils.error_handlers import ValidationError as AppValidationError


def _file(silos=(), silo=None, **agent):
    return AgentExportFileSchema(
        metadata=ExportMetadataSchema(), agent=ExportAgentSchema(name="a", **agent), silos=list(silos), silo=silo,
    )


def _definition(name):
    return ExportSiloSchema(name=name, type="CUSTOM")


def test_an_old_file_has_one_silo_and_says_nothing_about_file_access():
    [entry] = silo_entries(_file(silo=_definition("kb"), silo_name="kb"))

    assert (entry.name, entry.can_get_files, entry.silo.name) == ("kb", None, "kb")
    assert silo_list_warnings(_file(silo=_definition("kb"), silo_name="kb")) == []


def test_an_old_file_may_bundle_a_silo_it_does_not_name_or_name_one_it_does_not_bundle():
    assert [(e.name, e.silo is not None) for e in silo_entries(_file(silo=_definition("kb")))] == [("kb", True)]
    assert [(e.name, e.silo is not None) for e in silo_entries(_file(silo_name="kb"))] == [("kb", False)]
    assert silo_entries(_file()) == []


def test_the_bundled_list_is_preferred_over_the_old_fields():
    entries = silo_entries(_file(
        silos=[ExportAgentSiloSchema(name="b", silo=_definition("b")), ExportAgentSiloSchema(name="c")],
        silo=_definition("b"), silo_name="b", silo_names=["b", "c"], silo_can_get_files=[False],
    ))

    assert [(e.name, e.can_get_files, e.silo is not None) for e in entries] == [("b", False, True), ("c", None, False)]


def test_the_names_are_preferred_over_the_first_name():
    agent = ExportAgentSchema(name="a", silo_name="x", silo_names=["y", "x"])

    assert agent_silo_names(agent) == ["y", "x"]


@pytest.mark.parametrize("field, value", [
    ("silo_names", ["s"] * 101),
    ("silo_names", ["s" * 256]),
    ("silo_can_get_files", [True] * 101),
    ("silo_can_save_files", [True] * 101),
])
def test_the_lists_of_a_file_are_bounded(field, value):
    with pytest.raises(ValidationError):
        ExportAgentSchema(name="a", **{field: value})


@pytest.mark.parametrize("stored, wanted, expected, reported", [
    (False, None, False, False),
    (True, None, True, False),
    (False, True, True, True),
    (False, False, False, False),
    (True, False, False, False),
    (None, None, True, False),  # newly attached
])
def test_attaching_applies_the_file_setting_over_the_stored_one(stored, wanted, expected, reported):
    association = MagicMock(silo_id=3, can_get_files=stored, can_save_files=False)
    agent = MagicMock(silo_associations=[association] if stored is not None else [])
    agent.set_silo_ids.side_effect = lambda ids: setattr(agent, "silo_associations", [association])
    warnings = []

    attach_silos(agent, {3: wanted}, warnings)

    agent.set_silo_ids.assert_called_once_with([3])
    assert association.can_get_files is expected and bool(warnings) is reported


def test_a_file_says_which_silos_had_saving_on():
    new = _file(silo_names=["b", "c"], silo_can_save_files=[True])
    bundled = _file(
        silos=[ExportAgentSiloSchema(name="b"), ExportAgentSiloSchema(name="c")], silo_can_save_files=[False, True]
    )

    assert [e.can_save_files for e in silo_entries(new)] == [True, False]
    assert [e.can_save_files for e in silo_entries(bundled)] == [False, True]
    assert [e.can_save_files for e in silo_entries(_file(silo=_definition("kb"), silo_name="kb"))] == [False]


@pytest.mark.parametrize("stored, warned", [(True, True), (False, False), (None, False)])  # None: newly attached
def test_attaching_never_leaves_saving_on(stored, warned):
    association = MagicMock(silo_id=3, can_get_files=True, can_save_files=stored)
    agent = MagicMock(silo_associations=[association])
    warnings = []

    attach_silos(agent, {3: None}, warnings)

    assert association.can_save_files is False and len(warnings) == int(warned)


def _chain(outer, cause):
    try:
        try:
            raise cause
        except Exception:
            raise outer
    except Exception as exc:
        return exc


def test_the_reason_of_a_failure_never_carries_database_or_schema_text():
    database = SQLAlchemyError("INSERT secret")
    try:
        ExportAgentSchema(name="a", silo_names="secret")
    except ValidationError as exc:
        schema = exc

    for error in (database, schema, RuntimeError("secret"), _chain(ValueError("wrapped secret"), database),
                  _chain(ValueError("outer secret"), _chain(ValueError("inner"), database))):
        assert safe_reason(error) == "unexpected error"
    assert safe_reason(ValueError("Select a service")) == "Select a service"
    assert safe_reason(AppValidationError("Bad loader")) == "Bad loader"


@pytest.mark.parametrize("error", [TypeError("secret"), ValueError("secret")])
def test_a_filter_check_that_breaks_attaches_nothing_and_shows_no_value(monkeypatch, error):
    from services.agent_service import AgentService

    monkeypatch.setattr(AgentService, "validate_fixed_filters", MagicMock(side_effect=error))
    warnings = []

    assert keep_fixed_filters_applicable(MagicMock(), MagicMock(), {1: True}, warnings, {}) == {}
    assert len(warnings) == 1 and "secret" not in warnings[0]
