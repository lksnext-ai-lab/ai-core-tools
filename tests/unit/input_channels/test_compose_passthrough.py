"""The docker compose backend service passes through every input channel variable the backend reads.

The backend has no ``env_file:``: a variable missing from its ``environment:`` list is silently ignored in Docker,
so an operator's ``.env`` change (the kill switch included) would have no effect.
"""

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[3]
CONFIG_SOURCE = ROOT / "backend" / "utils" / "input_channels_config.py"
COMPOSE_FILE = ROOT / "docker" / "docker-compose.yaml"
EXTRA_VARIABLES = {"DBOS_APPLICATION_VERSION"}  # read by scheduling/periodic_agent_task.py


def _variables_read_by_the_backend() -> set[str]:
    names = set(re.findall(r'"(INPUT_CHANNELS_[A-Z0-9_]+)"', CONFIG_SOURCE.read_text(encoding="utf-8")))
    assert "INPUT_CHANNELS_ENABLED" in names  # the scan itself works
    return names | EXTRA_VARIABLES


def _backend_environment() -> dict[str, str]:
    compose = yaml.safe_load(COMPOSE_FILE.read_text(encoding="utf-8"))
    environment = compose["services"]["backend"]["environment"]
    if isinstance(environment, list):
        environment = dict(item.split("=", 1) for item in environment)
    return environment


def test_every_input_channel_variable_is_passed_to_the_backend_from_the_host_env():
    environment = _backend_environment()
    missing = sorted(_variables_read_by_the_backend() - environment.keys())
    assert missing == [], f"add to docker/docker-compose.yaml backend.environment: {missing}"
    for name in _variables_read_by_the_backend():
        assert re.fullmatch(rf"\$\{{{name}(:-[^}}]*)?\}}", str(environment[name])), name
