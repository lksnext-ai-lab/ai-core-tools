from unittest.mock import patch

import pytest


@pytest.fixture(autouse=True)
def _no_a2a_db_specs():
    """create_agent loads A2A specs with its own DB session; unit tests link no connections."""
    with patch("tools.agentTools.load_specs_for_agent", return_value=[]):
        yield
