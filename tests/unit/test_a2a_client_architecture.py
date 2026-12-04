"""Architecture guards of the A2A client (plan step_016, G-8, NFR-1).

* nothing under ``backend/`` may be named ``a2a`` (it would shadow the SDK package on ``sys.path``);
* the execution services and the memory builders know nothing about the A2A client: tools are wired in
  ``tools/agentTools.py`` only;
* the SDK (``a2a.*``) is imported only by ``services/a2a_client/sdk_adapter.py`` and the A2A server
  (``services/a2a_server``, ``routers/a2a_server``, its task repository).
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[2] / "backend"

_A2A_CLIENT_MODULE_PREFIXES = (
    "services.a2a_client",
    "models.a2a_connection",
    "repositories.a2a_connection",
)

# The services must not reference the A2A client at all.
_NO_A2A_FILES = [
    BACKEND / "services" / "agent_execution_service.py",
    BACKEND / "services" / "agent_streaming_service.py",
    # Memory builders: checkpointer cache, middleware factory and history normalisation.
    BACKEND / "services" / "agent_cache_service.py",
    BACKEND / "tools" / "middleware" / "factory.py",
    BACKEND / "tools" / "middleware" / "history_normalizer.py",
]


def _imports(path: Path) -> list[tuple[str, str]]:
    """``(module, imported_name)`` of every import in the file, lazy ones inside functions included."""
    found = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found += [(a.name, "") for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            found += [(node.module, a.name) for a in node.names]
    return found


def _is_client_module(module: str) -> bool:
    return module.startswith(_A2A_CLIENT_MODULE_PREFIXES)


def _py_files(*roots: Path):
    for root in roots:
        yield from (p for p in root.rglob("*.py") if "__pycache__" not in p.parts)


def test_no_module_or_package_named_a2a_under_backend():
    offenders = [
        str(p.relative_to(BACKEND))
        for p in BACKEND.rglob("*")
        if "__pycache__" not in p.parts
        and ".claude" not in p.parts
        and ((p.is_file() and p.name == "a2a.py") or (p.is_dir() and p.name == "a2a"))
    ]
    assert offenders == []


def test_execution_services_and_memory_builders_never_import_the_a2a_client():
    offenders = []
    for path in _NO_A2A_FILES:
        assert path.exists(), path
        for module, name in _imports(path):
            if _is_client_module(module) or name.startswith("A2A"):
                offenders.append(
                    f"{path.relative_to(BACKEND)}: {module} {name}".strip()
                )
    assert offenders == []


def test_only_agent_tools_and_the_tool_itself_import_the_a2a_client_in_tools():
    allowed = {
        BACKEND / "tools" / "agentTools.py",
        BACKEND / "tools" / "a2a_remote_agent_tool.py",
    }
    offenders = [
        str(p.relative_to(BACKEND))
        for p in _py_files(BACKEND / "tools")
        if p not in allowed and any(_is_client_module(m) for m, _ in _imports(p))
    ]
    assert offenders == []


def test_agent_tools_never_touch_the_orm_or_sqlalchemy_for_a2a():
    """The tool layer gets plain specs (``load_specs_for_agent``); no ORM model/repository/session of A2A."""
    modules = [m for m, _ in _imports(BACKEND / "tools" / "agentTools.py")]
    assert not [
        m
        for m in modules
        if m.startswith(("models.a2a_connection", "repositories.a2a_connection"))
    ]
    names = {n for _, n in _imports(BACKEND / "tools" / "agentTools.py")}
    assert not names & {
        "AgentA2AConnection",
        "A2AConnection",
        "selectinload",
        "A2AConnectionRepository",
    }


def test_the_chat_reset_is_the_only_service_touch_of_the_continuity_repository():
    chat = (BACKEND / "services" / "internal_chat" / "chat_service.py").read_text(
        encoding="utf-8"
    )
    hits = [m.group(0) for m in re.finditer(r"A2A\w+|a2a_\w+", chat)]
    assert set(hits) <= {
        "A2AConnectionContextRepository",
        "a2a_connection_context_repository",
    }


def _sdk_imports(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found += [
                a.name
                for a in node.names
                if a.name == "a2a" or a.name.startswith("a2a.")
            ]
        elif (
            isinstance(node, ast.ImportFrom)
            and node.level == 0
            and node.module
            and (node.module == "a2a" or node.module.startswith("a2a."))
        ):
            found.append(node.module)
    return found


_SDK_ALLOWED = (
    BACKEND / "services" / "a2a_client" / "sdk_adapter.py",
    BACKEND / "services" / "a2a_server",
    BACKEND / "routers" / "a2a_server",
    # The SDK's task table binding of the A2A server.
    BACKEND / "repositories" / "a2a_task_repository.py",
)


def test_only_the_adapter_and_the_a2a_server_import_the_a2a_sdk():
    offenders = {}
    for path in _py_files(BACKEND):
        if ".claude" in path.parts or any(
            path == a or a in path.parents for a in _SDK_ALLOWED
        ):
            continue
        imports = _sdk_imports(path)
        if imports:
            offenders[str(path.relative_to(BACKEND))] = imports
    assert offenders == {}
    assert _sdk_imports(BACKEND / "services" / "a2a_client" / "sdk_adapter.py")


def test_both_execution_services_pass_the_conversation_id_to_create_agent():
    for name in ("agent_execution_service.py", "agent_streaming_service.py"):
        tree = ast.parse((BACKEND / "services" / name).read_text(encoding="utf-8"))
        calls = [
            n
            for n in ast.walk(tree)
            if isinstance(n, ast.Call)
            and (
                getattr(n.func, "id", None) == "create_agent"
                or getattr(n.func, "attr", None) == "create_agent"
            )
        ]
        assert calls, name
        for call in calls:
            kw = {k.arg: k.value for k in call.keywords}
            assert "conversation_id" in kw, name
            value = kw["conversation_id"]
            assert not (isinstance(value, ast.Constant) and value.value is None), name
