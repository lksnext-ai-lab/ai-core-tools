from types import SimpleNamespace

import pytest

from utils.skill_json import requires_code_interpreter


@pytest.mark.parametrize(
    "allowed_tools, expected",
    [('["code_interpreter"]', True), ('["Read", "code_interpreter"]', True), ('["Read"]', False), (None, False), ("not json", False)],
)
def test_requires_code_interpreter_reads_allowed_tools(allowed_tools, expected):
    assert requires_code_interpreter(SimpleNamespace(allowed_tools=allowed_tools, skill_id=1)) is expected
