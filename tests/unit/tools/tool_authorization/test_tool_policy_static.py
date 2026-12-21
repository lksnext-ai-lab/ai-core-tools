"""Static guards: tenuo stays confined to tool_policy.py, forbidden Tenuo APIs never appear, no import cycle."""
from __future__ import annotations

import ast
import re
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[4]
BACKEND = ROOT / "backend"
TRANSLATOR = BACKEND / "tools" / "middleware" / "tool_policy.py"

# Names that must not appear anywhere under backend/ (Tenuo adapters, cloud client, global registries/config).
FORBIDDEN_EVERYWHERE = (
    "tenuo.langchain", "tenuo.langgraph", "guard_tools", "TenuoTool", "tenuo.connect", "budget_http",
    "auto_configure", "auto_protect", "audit_logger", "SigningKey.from_env", "Runtime.install",
    "KeyRegistry", "tenuo.testing", "allow_all", "session_scope", "bind_runtime", "control_plane",
    "ControlPlaneClient", "tenuo.mcp", "tenuo.fastapi", "tenuo.a2a", "tenuo.decorators",
)
# Generic words that other, unrelated backend code legitimately uses: forbidden only in files that mention tenuo.
FORBIDDEN_IN_TENUO_FILES = (r"get_or_create", r"\bconfigure\(")


def _backend_files():
    return [p for p in BACKEND.rglob("*.py") if "__pycache__" not in p.parts]


def _imports_tenuo(path: Path) -> bool:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import) and any(a.name.split(".")[0] == "tenuo" for a in node.names):
            return True
        if isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == "tenuo":
            return True
        # importlib.import_module("tenuo...") / import_module("tenuo") / __import__("tenuo")
        if isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant) \
                and isinstance(node.args[0].value, str) and node.args[0].value.split(".")[0] == "tenuo":
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            if name in ("import_module", "__import__"):
                return True
    return False


def test_only_tool_policy_imports_tenuo():
    importers = sorted(str(p.relative_to(BACKEND)) for p in _backend_files() if _imports_tenuo(p))
    assert importers == ["tools/middleware/tool_policy.py"]


def test_tenuo_is_imported_lazily_never_at_module_level():
    tree = ast.parse(TRANSLATOR.read_text(encoding="utf-8"))
    for node in tree.body:  # module level statements only
        assert not (isinstance(node, ast.Import) and any(a.name.split(".")[0] == "tenuo" for a in node.names))
        assert not (isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == "tenuo")


def test_forbidden_tenuo_apis_never_appear():
    offenders = []
    for path in _backend_files():
        text = path.read_text(encoding="utf-8")
        for name in FORBIDDEN_EVERYWHERE:
            if name in text:
                offenders.append((str(path.relative_to(BACKEND)), name))
        if "tenuo" in text.lower():
            for pattern in FORBIDDEN_IN_TENUO_FILES:
                if re.search(pattern, text):
                    offenders.append((str(path.relative_to(BACKEND)), pattern))
        if re.search(r"tenuo(\.config)?\.configure\b", text) or re.search(r"from tenuo(\.config)? import[^\n]*\bconfigure\b", text):
            offenders.append((str(path.relative_to(BACKEND)), "configure"))
    assert offenders == []


def test_nothing_else_reaches_into_sys_modules_for_tenuo():
    offenders = [str(p.relative_to(BACKEND)) for p in _backend_files()
                 if p != TRANSLATOR and re.search(r"sys\.modules\[[^\]]*tenuo", p.read_text(encoding="utf-8"))]
    assert offenders == []


def test_translator_does_not_read_the_issuer_key_from_env():
    text = TRANSLATOR.read_text(encoding="utf-8")
    # TENUO_ISSUER_KEY only appears in the scrub list, never as an os.environ read
    assert not re.search(r"os\.(environ\.get|getenv)\(", text)
    assert "environ[" not in text


def test_schemas_import_without_cycle_in_a_fresh_interpreter():
    code = textwrap.dedent(f"""
        import sys
        sys.path.insert(0, {str(BACKEND)!r})
        import schemas.middleware_schemas as m
        assert "tenuo" not in sys.modules, "importing the schemas must not load tenuo"
        assert "tools.middleware.tool_policy" not in sys.modules
        m.ToolAuthorizationConfig.model_validate({{"tools": {{"t": {{}}}}}})
        assert "tools.middleware.tool_policy" in sys.modules
        print("OK")
    """)
    proc = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, timeout=120,
                          cwd=str(BACKEND))
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert proc.stdout.strip().endswith("OK")


def test_translator_imports_first_in_a_fresh_interpreter():
    code = textwrap.dedent(f"""
        import sys
        sys.path.insert(0, {str(BACKEND)!r})
        import tools.middleware.tool_policy as tp
        import schemas.middleware_schemas
        assert "tenuo" not in sys.modules
        print("OK")
    """)
    proc = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, timeout=120,
                          cwd=str(BACKEND))
    assert proc.returncode == 0, proc.stderr[-2000:]
