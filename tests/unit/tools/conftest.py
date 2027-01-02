from unittest.mock import patch

import pytest


@pytest.fixture(autouse=True)
def _no_a2a_db_specs():
    """create_agent loads A2A specs with its own DB session; unit tests link no connections."""
    with patch("tools.agentTools.load_specs_for_agent", return_value=[]):
        yield


@pytest.fixture(autouse=True)
def _no_db_silos():
    """create_agent loads the attached silos with its own DB session; tests that need silos patch this again."""
    with patch("tools.agentTools.load_agent_silos", return_value={}):
        yield
