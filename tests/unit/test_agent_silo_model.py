"""``agent_silos`` is the only record of an agent's silos (FR-7, migration agsilo002)."""

import pytest
from models.agent import Agent
from models.ocr_agent import OCRAgent
from models.silo import Silo


@pytest.mark.parametrize("model", [Agent, OCRAgent])
def test_an_agent_has_no_single_silo_attribute(model):
    # No compatibility property either: a forgotten reader or writer must fail loudly.
    assert not hasattr(model, "silo_id") and not hasattr(model, "silo")
    assert "silo_id" not in Agent.__table__.c and not hasattr(Silo, "agents")
    for name in ("silo_id", "silo"):
        with pytest.raises(TypeError):
            model(**{name: None})
