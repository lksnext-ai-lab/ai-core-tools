"""Every provider kit module must import on its own (a cycle with ``inbound_kits`` once broke collection)."""

import os
import pathlib
import subprocess
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[4]
_KITS_DIR = pathlib.Path(__file__).parent / "kits"
_MODULES = sorted(p.stem for p in _KITS_DIR.glob("*.py") if p.stem != "__init__")


def test_there_is_at_least_one_provider_kit():
    assert "teams_bot" in _MODULES


@pytest.mark.parametrize("module", _MODULES)
def test_kit_module_imports_in_a_fresh_interpreter(module):
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join([str(_ROOT / "backend"), str(_ROOT)]),
    }
    code = f"import tests.unit.connectors.conformance.kits.{module}"
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr[-800:]


def test_inbound_kits_imports_in_a_fresh_interpreter():
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join([str(_ROOT / "backend"), str(_ROOT)]),
    }
    code = "import tests.unit.connectors.conformance.inbound_kits as k; assert 'teams_bot' in k.KITS"
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr[-800:]
