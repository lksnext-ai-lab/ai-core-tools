"""AC-4 baseline: ``GET /internal/apps/{id}/output-providers`` keeps its exact response.

The expected JSON is hand-written once from the current output; there is deliberately no
regeneration mode, so any later change to the response must edit the fixture on purpose.
"""

import json

import pytest
from connectors import registry as connectors_registry
from pydantic import TypeAdapter
from routers.internal import output_providers as router
from schemas.output_provider_schemas import OutputProviderDescriptorSchema

from .golden_support import FIXTURES


@pytest.mark.asyncio
async def test_output_providers_response_matches_baseline():
    raw = await router.list_output_providers(app_id=1, role=None)
    adapter = TypeAdapter(list[OutputProviderDescriptorSchema])  # same validation FastAPI applies (response_model)
    actual = adapter.dump_python(adapter.validate_python(raw), mode="json")
    expected = json.loads((FIXTURES / "output_providers_response.json").read_text(encoding="utf-8"))
    assert actual == expected


def test_registered_output_provider_keys_are_exactly_the_phase1_ones():
    keys = {provider.descriptor.key for provider in connectors_registry.list_output_providers()}
    assert keys == {"teams_workflow", "webhook"}
