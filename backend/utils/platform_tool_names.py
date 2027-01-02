"""Names of the tools the platform itself gives an agent.

Human-approval rules name tools, and an agent used as a tool is named after itself: an agent must not take one of
these names, or a rule could end up on the wrong tool.
"""

from utils.schema_utils import sanitize_identifier

PLATFORM_TOOL_NAMES = frozenset({
    "save_file_to_repository", "get_repository_file", "download_url_to_workspace", "fetch_file_in_base64",
    "load_skill", "read_skill_file",
    # Code interpreter: the sandbox tools. Its REPLs, one per language, are matched by their suffix.
    "python_repl", "bash_repl", "typescript_repl", "javascript_repl",
    "SandboxInfo", "PWD", "Read", "Write", "Edit", "Glob", "LS", "Grep", "Stat", "Bash", "BashOutput", "KillShell",
})


# The languages of the code interpreter are configurable, and so are the names of its REPL tools.
_REPL_SUFFIX = "_repl"


def is_platform_tool_name(agent_name: str) -> bool:
    """Whether an agent of this name, used as a tool, would be called like a platform tool."""
    if not agent_name:
        return False
    name = sanitize_identifier(agent_name)
    return name in PLATFORM_TOOL_NAMES or name.endswith(_REPL_SUFFIX)


def platform_name_message(agent_name: str) -> str:
    return f"'{agent_name}' is the name of a platform tool: choose another name for the agent"
