from pathlib import Path

from sqlalchemy import URL, event
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine


def database_url(path: Path) -> URL:
    return URL.create("sqlite+aiosqlite", database=str(path.absolute()))


def make_engine(path: Path) -> AsyncEngine:
    engine = create_async_engine(database_url(path), hide_parameters=True)

    @event.listens_for(engine.sync_engine, "connect")
    def enable_foreign_keys(connection, _):
        cursor = connection.cursor()
        try:
            cursor.execute("PRAGMA foreign_keys=ON")
        finally:
            cursor.close()

    return engine
