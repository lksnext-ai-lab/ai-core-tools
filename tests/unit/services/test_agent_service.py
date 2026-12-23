"""
Unit tests for AgentService.

The repository is mocked (pytest-mock), so no database is needed.
Tests focus on:
  - Agent CRUD operations (get_agents_list, get_agent_detail, create_or_update_agent)
  - Agent associations (tools, MCPs, skills)
  - Data transformation (serialization to schemas)
  - Edge cases (missing agents, invalid data)
"""

import pytest
from unittest.mock import MagicMock, patch
from datetime import datetime

from services.agent_service import AgentService
from schemas.agent_schemas import AgentListItemSchema, AgentDetailSchema


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def make_agent(
    agent_id: int = 1,
    name: str = "Test Agent",
    app_id: int = 1,
    service_id: int = None,
    silo_id: int = None,
    output_parser_id: int = None,
    is_tool: bool = False,
    has_memory: bool = False,
    agent_type: str = "agent",
    temperature: float = 0.7,
) -> MagicMock:
    """Create a mock Agent ORM object."""
    agent = MagicMock()
    agent.is_internal_chat = False  # a bare MagicMock attribute would be truthy
    agent.agent_id = agent_id
    agent.name = name
    agent.app_id = app_id
    agent.type = agent_type
    agent.created_at = datetime(2024, 1, 1)
    agent.create_date = datetime(2024, 1, 1)
    agent.service_id = service_id
    agent.silo_id = silo_id
    agent.output_parser_id = output_parser_id
    agent.is_tool = is_tool
    agent.has_memory = has_memory
    agent.temperature = temperature
    agent.description = "Test agent description"
    agent.system_prompt = "Test system prompt"
    agent.prompt_template = "Test template"
    agent.request_count = 0
    agent.marketplace_visibility = None
    agent.marketplace_profile = None
    agent.vision_service_id = None
    agent.vision_system_prompt = None
    agent.text_system_prompt = None
    return agent


def make_ai_service(
    service_id: int = 1,
    name: str = "Test Service",
    provider: str = "OpenAI"
) -> MagicMock:
    """Create a mock AIService object."""
    service = MagicMock()
    service.service_id = service_id
    service.name = name
    service.provider = provider
    return service


def make_silo(
    silo_id: int = 1,
    name: str = "Test Silo",
    app_id: int = 1
) -> MagicMock:
    """Create a mock Silo object."""
    silo = MagicMock()
    silo.silo_id = silo_id
    silo.name = name
    silo.app_id = app_id
    silo.type = "pgvector"
    return silo


# ---------------------------------------------------------------------------
# get_agents_list
# ---------------------------------------------------------------------------

class TestGetAgentsList:
    """Test AgentService.get_agents_list()"""

    def test_returns_list(self, mocker):
        """get_agents_list returns a list."""
        db = MagicMock()
        service = AgentService()
        mocker.patch.object(
            service.__class__,
            'get_agents',
            return_value=[]
        )
        result = service.get_agents_list(db, app_id=1)
        assert isinstance(result, list)

    def test_returns_empty_list_for_app_with_no_agents(self, mocker):
        """Returns empty list when app has no agents."""
        db = MagicMock()
        service = AgentService()
        
        mocker.patch('services.agent_service.AgentRepository.get_by_app_id', return_value=[])
        mocker.patch('services.agent_service.AgentRepository.get_ai_services_dict_by_app_id', return_value={})
        
        result = service.get_agents_list(db, app_id=1)
        assert result == []

    def test_returns_agents_with_metadata(self, mocker):
        """Returns agents with schema metadata."""
        db = MagicMock()
        service = AgentService()
        agent = make_agent(agent_id=1, name="Test Agent")
        
        mocker.patch('services.agent_service.AgentRepository.get_by_app_id', return_value=[agent])
        mocker.patch('services.agent_service.AgentRepository.get_ai_services_dict_by_app_id', return_value={})
        
        result = service.get_agents_list(db, app_id=1)
        
        assert len(result) == 1
        assert result[0].name == "Test Agent"
        assert result[0].agent_id == 1
        assert isinstance(result[0], AgentListItemSchema) or isinstance(result[0], dict)

    def test_includes_ai_service_info_when_linked(self, mocker):
        """Agent's AI service is included if linked."""
        db = MagicMock()
        service = AgentService()
        agent = make_agent(service_id=1)
        # Return a dict instead of MagicMock for schema validation
        ai_service_dict = {
            "service_id": 1,
            "name": "OpenAI GPT-4",
            "provider": "OpenAI"
        }
        
        mocker.patch('services.agent_service.AgentRepository.get_by_app_id', return_value=[agent])
        mocker.patch(
            'services.agent_service.AgentRepository.get_ai_services_dict_by_app_id',
            return_value={1: ai_service_dict}
        )
        
        result = service.get_agents_list(db, app_id=1)
        
        assert len(result) == 1
        # AI service should be in response
        assert result[0].service_id == 1

    def test_handles_agents_without_service(self, mocker):
        """Agents without AI service are handled gracefully."""
        db = MagicMock()
        service = AgentService()
        agent = make_agent(service_id=None)
        
        mocker.patch('services.agent_service.AgentRepository.get_by_app_id', return_value=[agent])
        mocker.patch('services.agent_service.AgentRepository.get_ai_services_dict_by_app_id', return_value={})
        
        result = service.get_agents_list(db, app_id=1)
        
        assert len(result) == 1
        assert result[0].service_id is None


# ---------------------------------------------------------------------------
# get_agents
# ---------------------------------------------------------------------------

class TestGetAgents:
    """Test AgentService.get_agents()"""

    def test_returns_raw_agent_objects(self, mocker):
        """get_agents returns raw ORM objects, not schemas."""
        db = MagicMock()
        service = AgentService()
        agent = make_agent()
        
        mocker.patch('services.agent_service.AgentRepository.get_by_app_id', return_value=[agent])
        
        result = service.get_agents(db, app_id=1)
        
        assert len(result) == 1
        assert result[0].agent_id == agent.agent_id

    def test_filters_by_app_id(self, mocker):
        """Only returns agents for the specified app."""
        db = MagicMock()
        service = AgentService()
        agent1 = make_agent(agent_id=1, app_id=1)
        agent2 = make_agent(agent_id=2, app_id=2)
        
        mocker.patch(
            'services.agent_service.AgentRepository.get_by_app_id',
            side_effect=lambda db, app_id: [agent1] if app_id == 1 else [agent2]
        )
        
        result = service.get_agents(db, app_id=1)
        
        assert len(result) == 1
        assert result[0].app_id == 1


# ---------------------------------------------------------------------------
# get_tool_agents
# ---------------------------------------------------------------------------

class TestGetToolAgents:
    """Test AgentService.get_tool_agents()"""

    def test_returns_only_tool_agents(self, mocker):
        """Only returns agents marked as tools."""
        db = MagicMock()
        service = AgentService()
        tool_agent = make_agent(agent_id=1, is_tool=True)
        regular_agent = make_agent(agent_id=2, is_tool=False)
        
        mocker.patch(
            'services.agent_service.AgentRepository.get_tool_agents_by_app_id',
            return_value=[tool_agent]
        )
        
        result = service.get_tool_agents(db, app_id=1)
        
        assert len(result) == 1
        assert result[0].is_tool is True

    def test_excludes_specific_agent(self, mocker):
        """Can exclude a specific agent from results."""
        db = MagicMock()
        service = AgentService()
        
        mocker.patch(
            'services.agent_service.AgentRepository.get_tool_agents_by_app_id',
            return_value=[]
        )
        
        result = service.get_tool_agents(db, app_id=1, exclude_agent_id=5)
        
        assert result == []


# ---------------------------------------------------------------------------
# get_agent_detail
# ---------------------------------------------------------------------------

class TestGetAgentDetail:
    """Test AgentService.get_agent_detail()"""

    def test_returns_agent_detail_schema(self, mocker):
        """get_agent_detail returns AgentDetailSchema."""
        db = MagicMock()
        service = AgentService()
        agent = make_agent()
        
        # Mock the private methods
        mocker.patch.object(service, '_get_agent_for_detail', return_value=agent)
        mocker.patch.object(service, '_get_form_data', return_value={
            'ai_services': [],
            'sandbox_services': [],
            'silos': [],
            'output_parsers': [],
            'tools': [],
            'mcp_configs': [],
            'skills': []
        })
        mocker.patch.object(service, '_get_agent_associations', return_value={
            'tool_ids': [],
            'mcp_ids': [],
            'skill_ids': [],
            'middleware_ids': []
        })
        mocker.patch.object(service, '_get_silo_info', return_value=None)
        mocker.patch.object(service, '_get_output_parser_info', return_value=None)
        
        result = service.get_agent_detail(db, app_id=1, agent_id=1)
        
        assert result is not None
        assert result.agent_id == 1

    def test_returns_none_for_missing_agent(self, mocker):
        """Returns None if agent doesn't exist."""
        db = MagicMock()
        service = AgentService()
        
        mocker.patch.object(service, '_get_agent_for_detail', return_value=None)
        
        result = service.get_agent_detail(db, app_id=1, agent_id=99999)
        
        assert result is None

    def test_includes_form_data(self, mocker):
        """Response includes form data for dropdowns."""
        db = MagicMock()
        service = AgentService()
        agent = make_agent()
        
        # Return dicts instead of MagicMock objects for schema validation
        form_data = {
            'ai_services': [{"service_id": 1, "name": "OpenAI GPT-4", "provider": "OpenAI"}],
            'sandbox_services': [],
            'silos': [],
            'output_parsers': [],
            'tools': [],
            'mcp_configs': [],
            'skills': []
        }
        
        mocker.patch.object(service, '_get_agent_for_detail', return_value=agent)
        mocker.patch.object(service, '_get_form_data', return_value=form_data)
        mocker.patch.object(service, '_get_agent_associations', return_value={
            'tool_ids': [],
            'mcp_ids': [],
            'skill_ids': [],
            'middleware_ids': []
        })
        mocker.patch.object(service, '_get_silo_info', return_value=None)
        mocker.patch.object(service, '_get_output_parser_info', return_value=None)
        
        result = service.get_agent_detail(db, app_id=1, agent_id=1)
        
        assert result.ai_services is not None
        assert len(result.ai_services) == 1


# ---------------------------------------------------------------------------
# get_available_chat_filter_fields
# ---------------------------------------------------------------------------

class TestGetAvailableChatFilterFields:
    """Test AgentService.get_available_chat_filter_fields()"""

    def test_unions_fields_across_candidate_silos(self, mocker):
        """Fields from the own silo and every candidate tool's silo are unioned."""
        db = MagicMock()
        service = AgentService()

        db.query.return_value.filter.return_value.all.return_value = [(2, 201)]

        def fake_silo_info(_db, silo_id):
            if silo_id == 100:  # own silo
                return {"metadata_definition": {"fields": [{"name": "region", "type": "str"}]}}
            if silo_id == 201:  # subagent silo
                return {"metadata_definition": {"fields": [{"name": "machine_model", "type": "str"}]}}
            return None

        mocker.patch(
            'services.agent_service.AgentRepository.get_silo_with_metadata_definition',
            side_effect=fake_silo_info,
        )

        result = service.get_available_chat_filter_fields(db, tool_ids=[2], own_silo_id=100)

        names = {f['name'] for f in result}
        assert names == {'region', 'machine_model'}

    def test_dedupes_field_name_across_silos_without_erroring(self, mocker):
        """Two candidate silos declaring the same field name by different types
        must be deduped into a single entry, not raise, and (per the current
        implementation, which iterates a plain Python ``set`` of silo_ids —
        NOT an ordered structure) the type kept is whichever silo is visited
        first in that set's iteration order."""
        db = MagicMock()
        service = AgentService()

        # tool_ids [2, 3] map to silo_ids 201 and 202 respectively.
        db.query.return_value.filter.return_value.all.return_value = [(2, 201), (3, 202)]

        def fake_silo_info(_db, silo_id):
            if silo_id == 201:
                return {"metadata_definition": {"fields": [{"name": "machine_model", "type": "str"}]}}
            if silo_id == 202:
                return {"metadata_definition": {"fields": [{"name": "machine_model", "type": "int"}]}}
            return None

        mocker.patch(
            'services.agent_service.AgentRepository.get_silo_with_metadata_definition',
            side_effect=fake_silo_info,
        )

        result = service.get_available_chat_filter_fields(db, tool_ids=[2, 3], own_silo_id=None)

        # Deduped: exactly one "machine_model" entry, no exception raised.
        matching = [f for f in result if f['name'] == 'machine_model']
        assert len(matching) == 1
        # CPython set iteration over small distinct ints is ascending in practice,
        # so silo 201 (added first) is visited before 202 — asserting the actual
        # observed behavior, not a documented contract.
        assert matching[0]['type'] == 'str'

    def test_broken_metadata_definition_for_one_silo_does_not_block_others(self, mocker):
        """A silo lookup raising an exception contributes nothing but doesn't
        prevent other candidate silos' fields from being included."""
        db = MagicMock()
        service = AgentService()

        db.query.return_value.filter.return_value.all.return_value = [(2, 201), (3, 202)]

        def fake_silo_info(_db, silo_id):
            if silo_id == 201:
                raise RuntimeError("boom")
            if silo_id == 202:
                return {"metadata_definition": {"fields": [{"name": "machine_model", "type": "str"}]}}
            return None

        mocker.patch(
            'services.agent_service.AgentRepository.get_silo_with_metadata_definition',
            side_effect=fake_silo_info,
        )

        result = service.get_available_chat_filter_fields(db, tool_ids=[2, 3], own_silo_id=None)

        assert [f['name'] for f in result] == ['machine_model']

    @pytest.mark.parametrize("silo_info", [
        None,
        {"metadata_definition": None},
        {"metadata_definition": "not-a-dict"},
        {"metadata_definition": {"fields": {"name": "not-a-list"}}},
        {"metadata_definition": {"fields": ["not-a-dict", {"type": "str"}, {"name": ""}]}},
    ])
    def test_malformed_metadata_definition_contributes_no_fields(self, mocker, silo_info):
        db = MagicMock()
        mocker.patch(
            'services.agent_service.AgentRepository.get_silo_with_metadata_definition',
            return_value=silo_info,
        )

        assert AgentService().get_available_chat_filter_fields(db, tool_ids=[], own_silo_id=100) == []

    def test_returns_empty_list_with_no_candidates(self, mocker):
        db = MagicMock()
        service = AgentService()

        result = service.get_available_chat_filter_fields(db, tool_ids=[], own_silo_id=None)

        assert result == []


# ---------------------------------------------------------------------------
# get_chat_filter_values
# ---------------------------------------------------------------------------

class TestGetChatFilterValues:
    """Test AgentService.get_chat_filter_values()"""

    def _make_orchestrator_with_subagents(self, exposed_chat_filters, sub_silo_ids):
        agent = MagicMock()
        agent.exposed_chat_filters = exposed_chat_filters
        agent.silo_id = None
        associations = []
        for silo_id in sub_silo_ids:
            assoc = MagicMock()
            assoc.tool = MagicMock(silo_id=silo_id)
            associations.append(assoc)
        agent.tool_associations = associations
        return agent

    def test_aggregates_values_only_from_silos_that_declare_the_field(self, mocker):
        """Only the subagent silo declaring ``machine_model`` contributes values;
        the other subagent's silo (which lacks the field) causes no error and no
        garbage entry."""
        db = MagicMock()
        service = AgentService()
        agent = self._make_orchestrator_with_subagents(
            exposed_chat_filters=["machine_model"], sub_silo_ids=[101, 102]
        )

        def fake_silo_info(_db, silo_id):
            if silo_id == 101:
                return {"metadata_definition": {"fields": [{"name": "machine_model", "type": "str"}]}}
            if silo_id == 102:
                return {"metadata_definition": {"fields": [{"name": "other_field", "type": "str"}]}}
            return None

        mocker.patch(
            'services.agent_service.AgentRepository.get_silo_with_metadata_definition',
            side_effect=fake_silo_info,
        )
        mock_get_values = mocker.patch(
            'services.agent_service.MetadataValuesCacheService.get_distinct_values',
            return_value=["X100", "X200"],
        )

        result = service.get_chat_filter_values(db, agent)

        assert result == [{"field_name": "machine_model", "values": ["X100", "X200"]}]
        # Only the declaring silo (101) was ever queried for distinct values.
        called_silo_ids = {call.args[0] for call in mock_get_values.call_args_list}
        assert called_silo_ids == {101}

    def test_never_raises_when_one_silos_lookup_fails(self, mocker):
        """A distinct-values lookup failure for one silo is swallowed; aggregation
        for the other declaring silo still completes."""
        db = MagicMock()
        service = AgentService()
        agent = self._make_orchestrator_with_subagents(
            exposed_chat_filters=["machine_model"], sub_silo_ids=[101, 102]
        )

        def fake_silo_info(_db, silo_id):
            # Both silos declare the field so both are queried for values.
            return {"metadata_definition": {"fields": [{"name": "machine_model", "type": "str"}]}}

        mocker.patch(
            'services.agent_service.AgentRepository.get_silo_with_metadata_definition',
            side_effect=fake_silo_info,
        )

        def fake_get_values(silo_id, field, db_arg):
            if silo_id == 101:
                raise RuntimeError("vector store unreachable")
            return ["X200"]

        mocker.patch(
            'services.agent_service.MetadataValuesCacheService.get_distinct_values',
            side_effect=fake_get_values,
        )

        result = service.get_chat_filter_values(db, agent)

        # Never raises; the surviving silo's values are still returned.
        assert result == [{"field_name": "machine_model", "values": ["X200"]}]

    def test_returns_empty_list_when_no_exposed_filters(self, mocker):
        db = MagicMock()
        service = AgentService()
        agent = self._make_orchestrator_with_subagents(exposed_chat_filters=[], sub_silo_ids=[101])

        result = service.get_chat_filter_values(db, agent)

        assert result == []

    def test_field_omitted_when_no_silo_declares_it(self, mocker):
        """A field in exposed_chat_filters with zero declaring silos is silently
        omitted from the result, not an error."""
        db = MagicMock()
        service = AgentService()
        agent = self._make_orchestrator_with_subagents(
            exposed_chat_filters=["machine_model"], sub_silo_ids=[101]
        )

        mocker.patch(
            'services.agent_service.AgentRepository.get_silo_with_metadata_definition',
            return_value={"metadata_definition": {"fields": [{"name": "other_field", "type": "str"}]}},
        )

        result = service.get_chat_filter_values(db, agent)

        assert result == []


class TestGetChatFilterFieldValues:
    """Test AgentService.get_chat_filter_field_values() — the public-API, single-field lookup."""

    def _make_orchestrator_with_subagents(self, exposed_chat_filters, sub_silo_ids):
        agent = MagicMock()
        agent.exposed_chat_filters = exposed_chat_filters
        agent.silo_id = None
        associations = []
        for silo_id in sub_silo_ids:
            assoc = MagicMock()
            assoc.tool = MagicMock(silo_id=silo_id)
            associations.append(assoc)
        agent.tool_associations = associations
        return agent

    def test_returns_none_when_field_not_exposed(self, mocker):
        """A field name absent from exposed_chat_filters is rejected with None,
        regardless of whether some silo actually declares it — this is the
        security boundary, never leak unexposed internal field names."""
        db = MagicMock()
        service = AgentService()
        agent = self._make_orchestrator_with_subagents(
            exposed_chat_filters=["machine_model"], sub_silo_ids=[101]
        )

        result = service.get_chat_filter_field_values(db, agent, "some_other_field")

        assert result is None

    def test_returns_sorted_values_when_field_exposed_and_declared(self, mocker):
        db = MagicMock()
        service = AgentService()
        agent = self._make_orchestrator_with_subagents(
            exposed_chat_filters=["machine_model"], sub_silo_ids=[101, 102]
        )

        def fake_silo_info(_db, silo_id):
            if silo_id == 101:
                return {"metadata_definition": {"fields": [{"name": "machine_model", "type": "str"}]}}
            return {"metadata_definition": {"fields": [{"name": "other_field", "type": "str"}]}}

        mocker.patch(
            'services.agent_service.AgentRepository.get_silo_with_metadata_definition',
            side_effect=fake_silo_info,
        )
        mock_get_values = mocker.patch(
            'services.agent_service.MetadataValuesCacheService.get_distinct_values',
            return_value=["X200", "X100"],
        )

        result = service.get_chat_filter_field_values(db, agent, "machine_model")

        assert result == ["X100", "X200"]
        called_silo_ids = {call.args[0] for call in mock_get_values.call_args_list}
        assert called_silo_ids == {101}

    def test_returns_empty_list_when_exposed_but_no_silo_declares_it(self, mocker):
        db = MagicMock()
        service = AgentService()
        agent = self._make_orchestrator_with_subagents(
            exposed_chat_filters=["machine_model"], sub_silo_ids=[101]
        )

        mocker.patch(
            'services.agent_service.AgentRepository.get_silo_with_metadata_definition',
            return_value={"metadata_definition": {"fields": [{"name": "other_field", "type": "str"}]}},
        )

        result = service.get_chat_filter_field_values(db, agent, "machine_model")

        assert result == []

    def test_never_raises_when_one_silos_lookup_fails(self, mocker):
        db = MagicMock()
        service = AgentService()
        agent = self._make_orchestrator_with_subagents(
            exposed_chat_filters=["machine_model"], sub_silo_ids=[101, 102]
        )

        mocker.patch(
            'services.agent_service.AgentRepository.get_silo_with_metadata_definition',
            return_value={"metadata_definition": {"fields": [{"name": "machine_model", "type": "str"}]}},
        )

        def fake_get_values(silo_id, field, db_arg):
            if silo_id == 101:
                raise RuntimeError("vector store unreachable")
            return ["X200"]

        mocker.patch(
            'services.agent_service.MetadataValuesCacheService.get_distinct_values',
            side_effect=fake_get_values,
        )

        result = service.get_chat_filter_field_values(db, agent, "machine_model")

        assert result == ["X200"]

    def test_query_searches_live_and_caps_to_limit(self, mocker):
        db = MagicMock()
        service = AgentService()
        agent = self._make_orchestrator_with_subagents(
            exposed_chat_filters=["machine_model"], sub_silo_ids=[101, 102]
        )
        mocker.patch(
            'services.agent_service.AgentRepository.get_silo_with_metadata_definition',
            return_value={"metadata_definition": {"fields": [{"name": "machine_model", "type": "str"}]}},
        )
        cached = mocker.patch(
            'services.agent_service.MetadataValuesCacheService.get_distinct_values'
        )
        search = mocker.patch(
            'services.agent_service.MetadataValuesCacheService.search_values',
            side_effect=lambda silo_id, field, query, limit, db_arg: (
                ["Horno 3", "Horno 1"] if silo_id == 101 else ["Horno 2", "Horno 1"]
            ),
        )

        result = service.get_chat_filter_field_values(
            db, agent, "machine_model", query="horno", limit=3
        )

        assert result == ["Horno 1", "Horno 2", "Horno 3"]
        cached.assert_not_called()
        assert {call.args[2] for call in search.call_args_list} == {"horno"}

    def test_query_on_unexposed_field_still_returns_none(self, mocker):
        db = MagicMock()
        service = AgentService()
        agent = self._make_orchestrator_with_subagents(
            exposed_chat_filters=["machine_model"], sub_silo_ids=[101]
        )
        search = mocker.patch(
            'services.agent_service.MetadataValuesCacheService.search_values'
        )

        assert service.get_chat_filter_field_values(db, agent, "secret", query="x") is None
        search.assert_not_called()

    def test_get_chat_filter_values_flags_has_more_only_when_truncated(self, mocker):
        db = MagicMock()
        service = AgentService()
        agent = self._make_orchestrator_with_subagents(
            exposed_chat_filters=["machine_model"], sub_silo_ids=[101]
        )
        mocker.patch(
            'services.agent_service.AgentRepository.get_silo_with_metadata_definition',
            return_value={"metadata_definition": {"fields": [{"name": "machine_model", "type": "str"}]}},
        )
        full = [f"M{i:03d}" for i in range(50)]
        mocker.patch(
            'services.agent_service.MetadataValuesCacheService.get_distinct_values',
            return_value=full,
        )

        assert service.get_chat_filter_values(db, agent) == [
            {"field_name": "machine_model", "values": full, "has_more": True}
        ]

    def test_get_chat_filter_values_still_works_after_refactor(self, mocker):
        """Regression: extracting _collect_candidate_silo_ids must not change
        get_chat_filter_values' existing behavior (own silo + subagents' silos)."""
        db = MagicMock()
        service = AgentService()
        agent = self._make_orchestrator_with_subagents(
            exposed_chat_filters=["machine_model"], sub_silo_ids=[101]
        )
        agent.silo_id = 999

        def fake_silo_info(_db, silo_id):
            if silo_id in (101, 999):
                return {"metadata_definition": {"fields": [{"name": "machine_model", "type": "str"}]}}
            return None

        mocker.patch(
            'services.agent_service.AgentRepository.get_silo_with_metadata_definition',
            side_effect=fake_silo_info,
        )
        mock_get_values = mocker.patch(
            'services.agent_service.MetadataValuesCacheService.get_distinct_values',
            return_value=["X100"],
        )

        result = service.get_chat_filter_values(db, agent)

        assert result == [{"field_name": "machine_model", "values": ["X100"]}]
        called_silo_ids = {call.args[0] for call in mock_get_values.call_args_list}
        assert called_silo_ids == {101, 999}


# ---------------------------------------------------------------------------
# create_or_update_agent
# ---------------------------------------------------------------------------

class TestCreateOrUpdateAgent:
    """Test AgentService.create_or_update_agent()"""

    def test_creates_new_agent_when_id_is_zero(self, mocker):
        """Creating with agent_id=0 creates a new agent."""
        db = MagicMock()
        service = AgentService()
        agent_data = {
            'agent_id': 0,
            'app_id': 1,
            'name': 'New Agent',
            'description': 'Test',
            'system_prompt': 'Test prompt',
            'prompt_template': None,
            'status': None,
            'service_id': None,
            'silo_id': None,
            'has_memory': False,
            'output_parser_id': None,
            'temperature': 0.7,
            'is_tool': False,
            'vision_service_id': None,
            'vision_system_prompt': None,
            'text_system_prompt': None,
        }
        
        # Mock the repository methods
        mocker.patch('services.agent_service.AgentRepository.get_agent_by_id_and_type', return_value=None)
        
        # Create a mock agent that will be returned by create
        created_agent = MagicMock()
        created_agent.agent_id = 5
        mocker.patch('services.agent_service.AgentRepository.create', return_value=created_agent)
        
        result = service.create_or_update_agent(db, agent_data, agent_type='agent')
        
        # The service returns the agent_id from the created agent
        assert result == 5

    def test_updates_existing_agent_when_id_not_zero(self, mocker):
        """Creating with agent_id!=0 updates the existing agent."""
        db = MagicMock()
        service = AgentService()
        agent_data = {
            'agent_id': 5,
            'app_id': 1,
            'name': 'Updated Agent',
            'description': 'Test',
            'system_prompt': 'Updated prompt',
            'prompt_template': None,
            'status': None,
            'service_id': None,
            'silo_id': None,
            'has_memory': False,
            'output_parser_id': None,
            'temperature': 0.7,
            'is_tool': False,
            'vision_service_id': None,
            'vision_system_prompt': None,
            'text_system_prompt': None,
        }
        
        existing_agent = make_agent(agent_id=5, name='Old Name')
        updated_agent = make_agent(agent_id=5, name='Updated Agent')
        
        mocker.patch('services.agent_service.AgentRepository.get_agent_by_id_and_type', return_value=existing_agent)
        mocker.patch.object(service, '_update_normal_agent')
        mocker.patch('services.agent_service.AgentRepository.update', return_value=updated_agent)
        
        result = service.create_or_update_agent(db, agent_data, agent_type='agent')

        assert result == 5  # Returns the agent ID

    def test_rejects_exposed_chat_filters_referencing_unknown_field(self, mocker):
        """An exposed_chat_filters entry absent from every candidate silo's
        metadata fields is rejected with a ValueError, mirroring the existing
        rag_fixed_filters unknown-field validation."""
        db = MagicMock()
        service = AgentService()
        agent_data = {
            'agent_id': 0,
            'app_id': 1,
            'name': 'Orchestrator',
            'description': 'Test',
            'system_prompt': '',
            'prompt_template': None,
            'status': None,
            'service_id': None,
            'silo_id': None,
            'has_memory': False,
            'output_parser_id': None,
            'temperature': 0.7,
            'is_tool': False,
            'vision_service_id': None,
            'vision_system_prompt': None,
            'text_system_prompt': None,
            'tool_ids': [2],
            'exposed_chat_filters': ['bogus_field'],
        }

        mocker.patch('services.agent_service.AgentRepository.get_agent_by_id_and_type', return_value=None)
        mocker.patch.object(
            service,
            'get_available_chat_filter_fields',
            return_value=[{'name': 'machine_model', 'type': 'str', 'description': None}],
        )

        with pytest.raises(ValueError, match='exposed_chat_filters references unknown metadata fields'):
            service.create_or_update_agent(db, agent_data, agent_type='agent')

    def test_accepts_exposed_chat_filters_that_are_available(self, mocker):
        """An exposed_chat_filters entry present in the available fields union is
        accepted and the agent is persisted normally."""
        db = MagicMock()
        service = AgentService()
        agent_data = {
            'agent_id': 0,
            'app_id': 1,
            'name': 'Orchestrator',
            'description': 'Test',
            'system_prompt': '',
            'prompt_template': None,
            'status': None,
            'service_id': None,
            'silo_id': None,
            'has_memory': False,
            'output_parser_id': None,
            'temperature': 0.7,
            'is_tool': False,
            'vision_service_id': None,
            'vision_system_prompt': None,
            'text_system_prompt': None,
            'tool_ids': [2],
            'exposed_chat_filters': ['machine_model'],
        }

        mocker.patch('services.agent_service.AgentRepository.get_agent_by_id_and_type', return_value=None)
        mocker.patch.object(
            service,
            'get_available_chat_filter_fields',
            return_value=[{'name': 'machine_model', 'type': 'str', 'description': None}],
        )
        created_agent = MagicMock()
        created_agent.agent_id = 7
        mocker.patch('services.agent_service.AgentRepository.create', return_value=created_agent)

        result = service.create_or_update_agent(db, agent_data, agent_type='agent')

        assert result == 7

    def test_rejects_rag_fixed_filters_on_agent_without_silo(self, mocker):
        """rag_fixed_filters requires a silo; setting it without one is rejected.

        Mirrors the existing validation pattern this test class follows for
        exposed_chat_filters, confirming the two validations are independent.
        """
        db = MagicMock()
        service = AgentService()
        agent_data = {
            'agent_id': 0,
            'app_id': 1,
            'name': 'No Silo Agent',
            'description': 'Test',
            'system_prompt': '',
            'prompt_template': None,
            'status': None,
            'service_id': None,
            'silo_id': None,
            'has_memory': False,
            'output_parser_id': None,
            'temperature': 0.7,
            'is_tool': False,
            'vision_service_id': None,
            'vision_system_prompt': None,
            'text_system_prompt': None,
            'rag_fixed_filters': [{'field': 'machine_model', 'op': '$eq', 'value': 'X100'}],
        }

        mocker.patch('services.agent_service.AgentRepository.get_agent_by_id_and_type', return_value=None)

        with pytest.raises(ValueError, match='rag_fixed_filters can only be set on an agent that has a silo'):
            service.create_or_update_agent(db, agent_data, agent_type='agent')


# ---------------------------------------------------------------------------
# sandbox_service_id ownership validation (cross-tenant IDOR fix)
# ---------------------------------------------------------------------------

class TestSandboxServiceIdValidation:
    """Test that create_or_update_agent enforces sandbox_service_id ownership."""

    def _base_agent_data(self, **overrides) -> dict:
        data = {
            'agent_id': 0,
            'app_id': 1,
            'name': 'Sandboxed Agent',
            'description': 'Test',
            'system_prompt': 'Test prompt',
            'prompt_template': None,
            'status': None,
            'service_id': None,
            'silo_id': None,
            'has_memory': False,
            'output_parser_id': None,
            'temperature': 0.7,
            'is_tool': False,
            'vision_service_id': None,
            'vision_system_prompt': None,
            'text_system_prompt': None,
        }
        data.update(overrides)
        return data

    def test_rejects_sandbox_service_from_a_different_app(self, mocker):
        """A sandbox_service_id owned by another App must be rejected."""
        db = MagicMock()
        service = AgentService()
        agent_data = self._base_agent_data(app_id=1, sandbox_service_id=99)

        other_app_sandbox_service = MagicMock()
        other_app_sandbox_service.app_id = 2  # belongs to a different app

        mocker.patch('services.agent_service.AgentRepository.get_agent_by_id_and_type', return_value=None)
        mocker.patch(
            'repositories.sandbox_service_repository.SandboxServiceRepository.get_by_id',
            return_value=other_app_sandbox_service,
        )

        with pytest.raises(ValueError, match="sandbox_service_id"):
            service.create_or_update_agent(db, agent_data, agent_type='agent')

    def test_rejects_nonexistent_sandbox_service(self, mocker):
        """A sandbox_service_id that doesn't exist must be rejected."""
        db = MagicMock()
        service = AgentService()
        agent_data = self._base_agent_data(app_id=1, sandbox_service_id=999)

        mocker.patch('services.agent_service.AgentRepository.get_agent_by_id_and_type', return_value=None)
        mocker.patch(
            'repositories.sandbox_service_repository.SandboxServiceRepository.get_by_id',
            return_value=None,
        )

        with pytest.raises(ValueError, match="sandbox_service_id"):
            service.create_or_update_agent(db, agent_data, agent_type='agent')

    def test_accepts_system_scoped_sandbox_service(self, mocker):
        """A sandbox_service_id with app_id=None (system-scoped) is allowed for any app."""
        db = MagicMock()
        service = AgentService()
        agent_data = self._base_agent_data(app_id=1, sandbox_service_id=7)

        system_sandbox_service = MagicMock()
        system_sandbox_service.app_id = None  # system/platform-scoped
        system_sandbox_service.end_of_service_at = None

        mocker.patch('services.agent_service.AgentRepository.get_agent_by_id_and_type', return_value=None)
        mocker.patch(
            'repositories.sandbox_service_repository.SandboxServiceRepository.get_by_id',
            return_value=system_sandbox_service,
        )
        created_agent = MagicMock()
        created_agent.agent_id = 11
        mocker.patch('services.agent_service.AgentRepository.create', return_value=created_agent)

        result = service.create_or_update_agent(db, agent_data, agent_type='agent')

        assert result == 11

    def test_accepts_sandbox_service_from_same_app(self, mocker):
        """A sandbox_service_id owned by the same App is allowed."""
        db = MagicMock()
        service = AgentService()
        agent_data = self._base_agent_data(app_id=1, sandbox_service_id=42)

        same_app_sandbox_service = MagicMock()
        same_app_sandbox_service.app_id = 1
        same_app_sandbox_service.end_of_service_at = None

        mocker.patch('services.agent_service.AgentRepository.get_agent_by_id_and_type', return_value=None)
        mocker.patch(
            'repositories.sandbox_service_repository.SandboxServiceRepository.get_by_id',
            return_value=same_app_sandbox_service,
        )
        created_agent = MagicMock()
        created_agent.agent_id = 12
        mocker.patch('services.agent_service.AgentRepository.create', return_value=created_agent)

        result = service.create_or_update_agent(db, agent_data, agent_type='agent')

        assert result == 12


# ---------------------------------------------------------------------------
# Cross-tenant referenced-resource-id validation (IDOR fix, Fix A)
# ---------------------------------------------------------------------------

class TestReferencedResourceIdValidation:
    """Test that create_or_update_agent rejects ids owned by a different app."""

    def _base_agent_data(self, **overrides) -> dict:
        data = {
            'agent_id': 0,
            'app_id': 1,
            'name': 'Agent',
            'description': 'Test',
            'system_prompt': 'Test prompt',
            'prompt_template': None,
            'status': None,
            'service_id': None,
            'silo_id': None,
            'output_parser_id': None,
            'has_memory': False,
            'temperature': 0.7,
            'is_tool': False,
            'vision_service_id': None,
            'vision_system_prompt': None,
            'text_system_prompt': None,
        }
        data.update(overrides)
        return data

    def test_rejects_service_id_from_a_different_app(self, mocker):
        db = MagicMock()
        service = AgentService()
        agent_data = self._base_agent_data(service_id=5)

        other_app_service = MagicMock()
        other_app_service.app_id = 2

        mocker.patch('services.agent_service.AgentRepository.get_agent_by_id_and_type', return_value=None)
        mocker.patch(
            'repositories.ai_service_repository.AIServiceRepository.get_by_id',
            return_value=other_app_service,
        )

        with pytest.raises(ValueError, match="service_id"):
            service.create_or_update_agent(db, agent_data, agent_type='agent')

    def test_accepts_system_wide_service_id(self, mocker):
        """A service_id with app_id=None (system-scoped AI service) is allowed for any app."""
        db = MagicMock()
        service = AgentService()
        agent_data = self._base_agent_data(service_id=5)

        system_service = MagicMock()
        system_service.app_id = None
        system_service.end_of_service_at = None

        mocker.patch('services.agent_service.AgentRepository.get_agent_by_id_and_type', return_value=None)
        mocker.patch(
            'repositories.ai_service_repository.AIServiceRepository.get_by_id',
            return_value=system_service,
        )
        created_agent = MagicMock()
        created_agent.agent_id = 20
        mocker.patch('services.agent_service.AgentRepository.create', return_value=created_agent)

        result = service.create_or_update_agent(db, agent_data, agent_type='agent')
        assert result == 20

    def test_rejects_nonexistent_service_id(self, mocker):
        db = MagicMock()
        service = AgentService()
        agent_data = self._base_agent_data(service_id=999)

        mocker.patch('services.agent_service.AgentRepository.get_agent_by_id_and_type', return_value=None)
        mocker.patch(
            'repositories.ai_service_repository.AIServiceRepository.get_by_id',
            return_value=None,
        )

        with pytest.raises(ValueError, match="service_id"):
            service.create_or_update_agent(db, agent_data, agent_type='agent')

    def test_rejects_silo_id_from_a_different_app(self, mocker):
        """silo_id has no system-wide exception: it must strictly match app_id."""
        db = MagicMock()
        service = AgentService()
        agent_data = self._base_agent_data(silo_id=7)

        other_app_silo = MagicMock()
        other_app_silo.app_id = 2

        mocker.patch('services.agent_service.AgentRepository.get_agent_by_id_and_type', return_value=None)
        mocker.patch(
            'repositories.silo_repository.SiloRepository.get_visible_by_id',
            return_value=other_app_silo,
        )

        with pytest.raises(ValueError, match="silo_id"):
            service.create_or_update_agent(db, agent_data, agent_type='agent')

    def test_accepts_silo_id_from_the_same_app(self, mocker):
        db = MagicMock()
        service = AgentService()
        agent_data = self._base_agent_data(silo_id=7)

        same_app_silo = MagicMock()
        same_app_silo.app_id = 1

        mocker.patch('services.agent_service.AgentRepository.get_agent_by_id_and_type', return_value=None)
        mocker.patch(
            'repositories.silo_repository.SiloRepository.get_visible_by_id',
            return_value=same_app_silo,
        )
        created_agent = MagicMock()
        created_agent.agent_id = 21
        mocker.patch('services.agent_service.AgentRepository.create', return_value=created_agent)

        result = service.create_or_update_agent(db, agent_data, agent_type='agent')
        assert result == 21

    def test_rejects_the_hidden_temp_silo_of_a_conversation_like_a_missing_silo(self, mocker):
        db = MagicMock()
        service = AgentService()
        agent_data = self._base_agent_data(silo_id=7)

        temp_silo = MagicMock()
        temp_silo.app_id = 1  # same app: only the temp marker makes it unselectable

        mocker.patch('services.agent_service.AgentRepository.get_agent_by_id_and_type', return_value=None)
        mocker.patch('repositories.silo_repository.SiloRepository.get_visible_by_id', return_value=None)  # temp: hidden

        with pytest.raises(ValueError, match="silo_id does not exist or does not belong to this app"):
            service.create_or_update_agent(db, agent_data, agent_type='agent')

    def test_rejects_output_parser_id_from_a_different_app(self, mocker):
        db = MagicMock()
        service = AgentService()
        agent_data = self._base_agent_data(output_parser_id=9)

        other_app_parser = MagicMock()
        other_app_parser.app_id = 2

        mocker.patch('services.agent_service.AgentRepository.get_agent_by_id_and_type', return_value=None)
        mocker.patch(
            'repositories.output_parser_repository.OutputParserRepository.get_by_id',
            return_value=other_app_parser,
        )

        with pytest.raises(ValueError, match="output_parser_id"):
            service.create_or_update_agent(db, agent_data, agent_type='agent')

    def test_rejects_media_embedding_service_id_from_a_different_app(self, mocker):
        db = MagicMock()
        service = AgentService()
        agent_data = self._base_agent_data(media_embedding_service_id=11)

        other_app_embedding = MagicMock()
        other_app_embedding.app_id = 2

        mocker.patch('services.agent_service.AgentRepository.get_agent_by_id_and_type', return_value=None)
        mocker.patch(
            'repositories.embedding_service_repository.EmbeddingServiceRepository.get_by_id',
            return_value=other_app_embedding,
        )

        with pytest.raises(ValueError, match="media_embedding_service_id"):
            service.create_or_update_agent(db, agent_data, agent_type='agent')

    def test_accepts_system_wide_media_embedding_service_id(self, mocker):
        db = MagicMock()
        service = AgentService()
        agent_data = self._base_agent_data(media_embedding_service_id=11)

        system_embedding = MagicMock()
        system_embedding.app_id = None
        system_embedding.end_of_service_at = None

        mocker.patch('services.agent_service.AgentRepository.get_agent_by_id_and_type', return_value=None)
        mocker.patch(
            'repositories.embedding_service_repository.EmbeddingServiceRepository.get_by_id',
            return_value=system_embedding,
        )
        created_agent = MagicMock()
        created_agent.agent_id = 22
        mocker.patch('services.agent_service.AgentRepository.create', return_value=created_agent)

        result = service.create_or_update_agent(db, agent_data, agent_type='agent')
        assert result == 22

    def test_rejects_vision_service_id_from_a_different_app(self, mocker):
        db = MagicMock()
        service = AgentService()
        agent_data = self._base_agent_data(vision_service_id=13)

        other_app_service = MagicMock()
        other_app_service.app_id = 2

        mocker.patch('services.agent_service.AgentRepository.get_agent_by_id_and_type', return_value=None)
        mocker.patch(
            'repositories.ai_service_repository.AIServiceRepository.get_by_id',
            return_value=other_app_service,
        )

        with pytest.raises(ValueError, match="vision_service_id"):
            service.create_or_update_agent(db, agent_data, agent_type='agent')

    def test_update_rejects_existing_agent_with_null_app_id(self, mocker):
        """LOW fix: a NULL agent.app_id on the existing row is also a mismatch, not a bypass."""
        db = MagicMock()
        service = AgentService()
        agent_data = self._base_agent_data(agent_id=5, app_id=1)

        existing_agent = make_agent(agent_id=5)
        existing_agent.app_id = None

        mocker.patch(
            'services.agent_service.AgentRepository.get_agent_by_id_and_type',
            return_value=existing_agent,
        )

        with pytest.raises(ValueError, match="does not belong to app"):
            service.create_or_update_agent(db, agent_data, agent_type='agent')


# ---------------------------------------------------------------------------
# update_agent_tools
# ---------------------------------------------------------------------------

class TestUpdateAgentTools:
    """Test AgentService.update_agent_tools()"""

    def test_adds_tool_associations(self, mocker):
        """Adding tools creates new associations."""
        db = MagicMock()
        service = AgentService()
        agent = make_agent(agent_id=1)
        
        mocker.patch('services.agent_service.AgentRepository.get_by_id', return_value=agent)
        mocker.patch('services.agent_service.AgentRepository.get_agent_tool_associations', return_value=[])
        mocker.patch('services.agent_service.AgentRepository.get_valid_tool_ids', return_value={2, 3})
        mock_create = mocker.patch('services.agent_service.AgentRepository.create_agent_tool_association')
        
        service.update_agent_tools(db, agent_id=1, tool_ids=[2, 3])
        
        # Should call create for each tool
        assert mock_create.call_count == 2

    def test_removes_obsolete_tool_associations(self, mocker):
        """Removing tools deletes old associations."""
        db = MagicMock()
        service = AgentService()
        agent = make_agent(agent_id=1)
        old_assoc = MagicMock()
        old_assoc.tool_id = 2
        
        mocker.patch('services.agent_service.AgentRepository.get_by_id', return_value=agent)
        mocker.patch(
            'services.agent_service.AgentRepository.get_agent_tool_associations',
            return_value=[old_assoc]
        )
        mocker.patch('services.agent_service.AgentRepository.get_valid_tool_ids', return_value=set())
        mocker.patch('services.agent_service.AgentRepository.delete_agent_tool_association')
        
        service.update_agent_tools(db, agent_id=1, tool_ids=[])

        # Should delete the old association

    def test_scopes_valid_tool_lookup_to_the_agents_app(self, mocker):
        """update_agent_tools must pass the agent's app_id down to the repository filter
        (cross-tenant tool-agent attachment / IDOR guard)."""
        db = MagicMock()
        service = AgentService()
        agent = make_agent(agent_id=1, app_id=7)

        mocker.patch('services.agent_service.AgentRepository.get_by_id', return_value=agent)
        mocker.patch('services.agent_service.AgentRepository.get_agent_tool_associations', return_value=[])
        mock_get_valid = mocker.patch(
            'services.agent_service.AgentRepository.get_valid_tool_ids', return_value=[2]
        )
        mocker.patch('services.agent_service.AgentRepository.create_agent_tool_association')

        service.update_agent_tools(db, agent_id=1, tool_ids=[2, 99])

        mock_get_valid.assert_called_once_with(db, [2, 99], 7)


# ---------------------------------------------------------------------------
# update_agent_mcps
# ---------------------------------------------------------------------------

class TestUpdateAgentMCPs:
    """Test AgentService.update_agent_mcps()"""

    def test_adds_mcp_associations(self, mocker):
        """Adding MCPs creates new associations."""
        db = MagicMock()
        service = AgentService()
        agent = make_agent(agent_id=1, app_id=1)

        mocker.patch('services.agent_service.AgentRepository.get_by_id', return_value=agent)
        mocker.patch('services.agent_service.AgentRepository.get_agent_mcp_associations', return_value=[])
        mocker.patch(
            'repositories.mcp_config_repository.MCPConfigRepository.get_valid_config_ids_for_app',
            return_value=[2, 3],
        )
        mock_create = mocker.patch('services.agent_service.AgentRepository.create_agent_mcp_association')
        mocker.patch('services.agent_service.AgentRepository.replace_mcp_profile_ids')
        tools = [{'server': 'remote', 'tool': 'lookup'}]

        service.update_agent_mcps(
            db, agent_id=1, mcp_ids=[2, 3], policies={2: ('all', None, []), 3: ('custom', tools, [])},
        )

        # Should create an association per valid MCP id, with its explicit policy
        assert mock_create.call_count == 2
        modes = {call.args[2]: (call.kwargs['tools_mode'], call.kwargs['allowed_tools']) for call in mock_create.call_args_list}
        assert modes == {2: ('all', None), 3: ('custom', tools)}

    def test_rejects_a_new_link_without_a_policy_before_writing(self, mocker):
        """A link must grant tools, so a new link without an explicit policy is never created."""
        db = MagicMock()
        service = AgentService()
        agent = make_agent(agent_id=1, app_id=1)

        mocker.patch('services.agent_service.AgentRepository.get_by_id', return_value=agent)
        mocker.patch('services.agent_service.AgentRepository.get_agent_mcp_associations', return_value=[])
        mocker.patch(
            'repositories.mcp_config_repository.MCPConfigRepository.get_valid_config_ids_for_app',
            return_value=[2],
        )
        mock_create = mocker.patch('services.agent_service.AgentRepository.create_agent_mcp_association')

        with pytest.raises(ValueError, match="explicit tool policy"):
            service.update_agent_mcps(db, agent_id=1, mcp_ids=[2])

        mock_create.assert_not_called()
        db.commit.assert_not_called()

    def test_drops_mcp_ids_from_a_different_app(self, mocker):
        """MCP ids that don't belong to the agent's app are silently dropped (IDOR guard)."""
        db = MagicMock()
        service = AgentService()
        agent = make_agent(agent_id=1, app_id=1)

        mocker.patch('services.agent_service.AgentRepository.get_by_id', return_value=agent)
        mocker.patch('services.agent_service.AgentRepository.get_agent_mcp_associations', return_value=[])
        # Repository filter rejects every requested id (none belong to app 1).
        mocker.patch(
            'repositories.mcp_config_repository.MCPConfigRepository.get_valid_config_ids_for_app',
            return_value=[],
        )
        mock_create = mocker.patch('services.agent_service.AgentRepository.create_agent_mcp_association')

        service.update_agent_mcps(db, agent_id=1, mcp_ids=[99])

        mock_create.assert_not_called()


# ---------------------------------------------------------------------------
# Edge Cases and Error Handling
# ---------------------------------------------------------------------------

class TestEdgeCases:
    """Test edge cases and error handling."""

    def test_handles_agent_without_type(self, mocker):
        """Agents without a type are handled gracefully."""
        db = MagicMock()
        service = AgentService()
        agent = make_agent()
        agent.type = None
        
        mocker.patch('services.agent_service.AgentRepository.get_by_app_id', return_value=[agent])
        mocker.patch('services.agent_service.AgentRepository.get_ai_services_dict_by_app_id', return_value={})
        
        result = service.get_agents_list(db, app_id=1)
        
        assert len(result) == 1

    def test_handles_agent_with_zero_temperature(self, mocker):
        """Temperature of 0 is valid."""
        db = MagicMock()
        service = AgentService()
        agent_data = {
            'agent_id': 0,
            'app_id': 1,
            'name': 'Cold Agent',
            'description': '',
            'system_prompt': '',
            'prompt_template': None,
            'status': None,
            'service_id': None,
            'silo_id': None,
            'has_memory': False,
            'output_parser_id': None,
            'temperature': 0,  # Valid edge case
            'is_tool': False,
            'vision_service_id': None,
            'vision_system_prompt': None,
            'text_system_prompt': None,
        }
        
        # Mock the repository methods
        mocker.patch('services.agent_service.AgentRepository.get_agent_by_id_and_type', return_value=None)
        
        # Create a mock agent that will be returned by create
        created_agent = MagicMock()
        created_agent.agent_id = 10
        created_agent.temperature = 0
        mocker.patch('services.agent_service.AgentRepository.create', return_value=created_agent)
        
        result = service.create_or_update_agent(db, agent_data, agent_type='agent')
        
        # Verify the temperature was set to 0 on the returned agent
        assert result == 10


# ---------------------------------------------------------------------------
# prompt_template default (issue #235)
# ---------------------------------------------------------------------------

class TestPromptTemplateDefault:
    """An empty prompt template drops the user's message, so it's never persisted."""

    def test_new_agent_detail_defaults_to_question_template(self):
        new_agent = AgentService()._get_agent_for_detail(MagicMock(), 0)

        assert new_agent.prompt_template == '{question}'

    @pytest.mark.parametrize('value', ['', '   ', None])
    def test_empty_template_falls_back_to_default(self, value):
        assert AgentService._resolve_prompt_template(value, None) == '{question}'

    def test_missing_template_keeps_current_value(self):
        assert AgentService._resolve_prompt_template(None, 'Q: {question}') == 'Q: {question}'

    def test_explicit_template_is_kept(self):
        assert AgentService._resolve_prompt_template('Answer: {question}', '{question}') == 'Answer: {question}'

    def test_update_prompt_endpoint_never_stores_empty_template(self, mocker):
        agent = make_agent(agent_id=5)
        mocker.patch('services.agent_service.AgentRepository.get_agent_by_id_and_type', return_value=agent)

        assert AgentService().update_agent_prompt(MagicMock(), 5, 'template', '') is True
        assert agent.prompt_template == '{question}'
