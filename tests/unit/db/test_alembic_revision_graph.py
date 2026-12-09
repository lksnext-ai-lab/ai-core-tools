from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory


def test_database_revision_is_resolvable_and_graph_has_single_head():
    repository_root = Path(__file__).resolve().parents[3]
    config = Config(str(repository_root / "alembic.ini"))
    script_directory = ScriptDirectory.from_config(config)

    assert script_directory.get_revision("9c7cea039bb7") is not None
    merge_revision = script_directory.get_revision("appadminscim001")

    assert merge_revision is not None
    assert set(merge_revision.down_revision) == {"appadmin001", "9c7cea039bb7"}
    assert script_directory.get_heads() == ["merge002_permmatrix_a2a"]
