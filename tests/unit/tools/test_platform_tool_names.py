"""The names the real sandbox tools have are all reserved, whatever languages are configured."""

from unittest.mock import MagicMock

import pytest

from tools import repository_file_tools, repository_save_tool, skill_tools
from tools.ai.fileTools import fetch_file_in_base64
from tools.sandbox.builtin_tools import create_sandbox_builtin_tools
from tools.sandbox.tool_factory import create_sandbox_repl_tools
from utils.platform_tool_names import is_platform_tool_name


def test_every_sandbox_tool_has_a_reserved_name():
    provider = MagicMock()
    provider.get_supported_languages.return_value = ["python", "bash", "typescript", "javascript", "r", "java"]

    tools = create_sandbox_repl_tools(MagicMock(), provider) + create_sandbox_builtin_tools(MagicMock(), provider)

    names = [tool.name for tool in tools]
    assert {"python_repl", "r_repl", "Bash", "KillShell"} <= set(names), names
    assert [name for name in names if not is_platform_tool_name(name)] == []


@pytest.mark.parametrize("name", [
    repository_save_tool.TOOL_NAME, repository_file_tools.TOOL_NAME, skill_tools.LOAD_SKILL_TOOL_NAME,
    skill_tools.READ_SKILL_FILE_TOOL_NAME, getattr(fetch_file_in_base64, "name", "fetch_file_in_base64"),
    "download_url_to_workspace",
])
def test_the_other_platform_tools_have_a_reserved_name(name):
    assert is_platform_tool_name(name)


@pytest.mark.parametrize("name, reserved", [
    ("data_repl", True), ("ruby repl", True), ("repl", False), ("Repl assistant", False), ("", False), (None, False),
])
def test_names_ending_like_a_repl_are_reserved(name, reserved):
    assert is_platform_tool_name(name) is reserved
