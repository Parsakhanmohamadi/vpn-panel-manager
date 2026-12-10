from pathlib import Path

from alembic import command
from alembic.config import Config


def migration_config(path: Path) -> Config:
    root = Path(__file__).resolve().parents[2]
    config = Config(str(root / "alembic.ini"))
    config.attributes["database_path"] = path
    return config


def upgrade_database(path: Path) -> None:
    command.upgrade(migration_config(path), "head")
