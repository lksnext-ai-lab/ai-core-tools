from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory


def test_database_revision_is_resolvable_and_graph_has_single_head():
    repository_root = Path(__file__).resolve().parents[3]
    config = Config(str(repository_root / "alembic.ini"))
    script_directory = ScriptDirectory.from_config(config)

    assert script_directory.get_revision("permmatrix001").down_revision == "appadmin001"
    assert script_directory.get_heads() == ["merge002_permmatrix_a2a"]
